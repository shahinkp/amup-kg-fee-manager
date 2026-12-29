"""Private staging fee API. No production or local-device data migration."""
import re
import hashlib
import json
from zoneinfo import ZoneInfo
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from fastapi import HTTPException, Depends
from pydantic import BaseModel, ConfigDict, Field
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

MONTHS = 'June July August September October November December January February March'.split()
FEES = ['Admission Fee','Diary','Special Fee','Book Fee'] + MONTHS
DEFAULT = dict(zip(FEES,[300000,3000,27000,110000]+[55000]*10))
ADMIN = 'admin'

def fail(msg, status=400):
    raise HTTPException(status,msg)

def require(ok,msg='Permission denied',status=403):
    if not ok: fail(msg,status)

def cents(x, zero=False):
    try:
        n=Decimal(str(x))*100
        if not n.is_finite() or n!=n.to_integral_value() or n<0 or n>100000000 or (not zero and n==0):
            raise ValueError()
        return int(n)
    except (ValueError,InvalidOperation,TypeError):
        fail('Invalid monetary amount')

def txt(x, limit=120, required=True):
    if not isinstance(x,str): fail('Invalid text')
    x=x.strip()
    if len(x)>limit or (required and not x): fail('Missing or invalid text')
    return x

def day(x):
    try: return date.fromisoformat(x).isoformat()
    except (ValueError,TypeError): fail('Invalid date')

def ident(x):
    if not isinstance(x,str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,80}',x) or x in ('.','..'): fail('Invalid identifier')
    return x

def yr(x):
    if not isinstance(x,str) or not re.fullmatch(r'20\d\d-\d\d',x) or (int(x[:4])+1)%100!=int(x[-2:]): fail('Invalid academic year')
    return x

def isadmin(u): return u.get('role')=='super_admin'
def canstudent(u,s): return isadmin(u) or (u.get('teacher') is True and u.get('division')==s.get('division'))
def duty_active(u):
    return bool(u.get('active') and u.get('admission_duty_from','9999-12-31')<=today()<=u.get('admission_duty_until',''))
def duty_student(u,s,username):
    return duty_active(u) and s.get('created_by')==username and s.get('admission_duty_created') is True and s.get('year')==u.get('admission_duty_year')
def settled(s,k):
    return sum(p['amount'] for p in s['payments'] if p['fee']==k)+sum(c['amount'] for c in s['concessions'] if c['fee']==k and c['status']=='Approved')
def month_range(a):
    start,end=a.get('from'),a.get('until')
    require(start in MONTHS and end in MONTHS and MONTHS.index(start)<=MONTHS.index(end),'Invalid month range',400)
    return MONTHS[MONTHS.index(start):MONTHS.index(end)+1]
def due(s,k): return s['fees'].get(k,0)-sum(p['amount'] for p in s['payments'] if p['fee']==k)-sum(c['amount'] for c in s['concessions'] if c['fee']==k and c['status']=='Approved')
def now(): return datetime.now(timezone.utc).isoformat()
def today(): return datetime.now(ZoneInfo('Asia/Kolkata')).date().isoformat()
def public_amounts(rows): return [dict(r,amount=r['amount']/100) for r in rows]
def config_default(): return {'years':{'2026-27':DEFAULT.copy()},'dueDay':1}
def cash_default(): return {'balance':0,'reserved':0,'bank':0,'spent':0,'cash_spent':0,'bank_spent':0}

def expense_split(b):
    # Legacy expenses did not record a payment mode. Allocate cash first;
    # preserve the original aggregate expense total and identify the assumption.
    legacy=b.get('spent',0)-b.get('cash_spent',0)-b.get('bank_spent',0)
    cash_legacy=min(max(0,legacy),max(0,b['balance']-b.get('cash_spent',0)))
    return b.get('cash_spent',0)+cash_legacy,b.get('bank_spent',0)+legacy-cash_legacy

def net_funds(b):
    cash_spent,bank_spent=expense_split(b)
    return b['balance']-cash_spent,b['bank']-bank_spent

class Command(BaseModel):
    model_config=ConfigDict(extra='forbid')
    op: str=Field(max_length=40)
    key: str=Field(pattern=r'^[a-zA-Z0-9_-]{16,80}$')
    data: dict

def install(app,database,collection,authenticated):
    def ref(db,group,key): return collection(db,'fee_'+group).document(ident(key))
    def staffref(db,key): return collection(db,'staff').document(ident(key))
    def get(ref,t,default=None):
        d=ref.get(transaction=t).to_dict()
        if d is None:
            if default is not None: return default
            fail('Record not found',404)
        return d
    def getcash(db,t,key): return get(ref(db,'cash',key),t,cash_default())
    def cfg(db,t=None): return get(ref(db,'settings','config'),t,config_default())
    def division_name(value):
        return ' '.join(txt(value,40).upper().split())
    def division_catalog(db,t):
        conf=cfg(db,t)
        catalog={k:list(v) for k,v in conf.get('divisions',{}).items()}
        # Preserve existing divisions from legacy student records.
        for doc in collection(db,'fee_students').stream(transaction=t):
            item=doc.to_dict(); y=item['year']; name=item['division']
            if name not in catalog.setdefault(y,[]): catalog[y].append(name)
        return conf,catalog

    @app.get('/api/fee/state')
    def state(identity=Depends(authenticated)):
        username,u=identity
        db=database()
        # Read a consistent snapshot, then project only authorized records.
        @firestore.transactional
        def read(t):
            u=get(staffref(db,username),t)
            require(u.get('active') and u.get('session_version',0)==identity[1].get('session_version',0))
            config=cfg(db,t)
            staff=[dict(id=s.id,**{k:s.to_dict().get(k) for k in ('name','teacher','officer','division','active','role','admission_duty_from','admission_duty_until','admission_duty_year')}) for s in collection(db,'staff').stream(transaction=t)]
            q=collection(db,'fee_students')
            if not isadmin(u):
                q=q.where(filter=FieldFilter('division','==',u.get('division'))) if u.get('teacher') else None
            ss=[s.to_dict() for s in q.stream(transaction=t)] if q is not None else []
            if not isadmin(u) and duty_active(u):
                own=collection(db,'fee_students').where(filter=FieldFilter('created_by','==',username))
                found={s['id']:s for s in ss}
                for doc in own.stream(transaction=t):
                    item=doc.to_dict()
                    if duty_student(u,item,username): found[item['id']]=item
                ss=list(found.values())
            cash={}
            for s in staff:
                if isadmin(u) or u.get('officer') or s['id']==username:
                    b=getcash(db,t,s['id'])
                    cash[s['id']]={k:v/100 for k,v in b.items() if isadmin(u) or k in ('balance','reserved')}
                    if s['id']==ADMIN:
                        nc,nb=net_funds(b)
                        cash[s['id']]['balance']=nc/100
                        if isadmin(u):
                            cash[s['id']]['bank']=nb/100
                            cash[s['id']]['legacy_expenses']=(b.get('spent',0)-b.get('cash_spent',0)-b.get('bank_spent',0))/100
            tq=collection(db,'fee_transfers')
            if isadmin(u):
                tr=[s.to_dict() for s in tq.stream(transaction=t)]
            else:
                found={}
                for field in ('from','to'):
                    for s in tq.where(filter=FieldFilter(field,'==',username)).stream(transaction=t): found[s.id]=s.to_dict()
                tr=list(found.values())
            ex=[s.to_dict() for s in collection(db,'fee_expenses').stream(transaction=t)] if isadmin(u) else []
            corrections=[]
            for doc in collection(db,'fee_payment_corrections').stream(transaction=t):
                item=doc.to_dict()
                if isadmin(u) or item['original']['by']==username:
                    corrections.append(dict(item,original=public_amounts([item['original']])[0],replacement=public_amounts([item['replacement']])[0] if item.get('replacement') else None))
            pp=[]; cc=[]; students=[]
            for s in ss:
                pp.extend(public_amounts(s['payments']))
                cc.extend(public_amounts(s['concessions']))
                students.append({k:v for k,v in s.items() if k not in ('payments','concessions','created_by')} | {'fees':{k:v/100 for k,v in s['fees'].items()}})
            catalog={k:list(v) for k,v in config.get('divisions',{}).items()}
            for item in ss:
                if item['division'] not in catalog.setdefault(item['year'],[]): catalog[item['year']].append(item['division'])
            if not isadmin(u): catalog={y:[v for v in names if (duty_active(u) and y==u.get('admission_duty_year')) or (u.get('teacher') and v==u.get('division'))] for y,names in catalog.items()}
            eq=collection(db,'fee_enquiries')
            if not isadmin(u):
                eq=eq.where(filter=FieldFilter('created_by','==',username))
            enquiries=[]
            for doc in eq.stream(transaction=t):
                e=doc.to_dict()
                # Staff retain access to their own enquiry receipts for reconciliation.
                enquiries.append(dict(e,advances=public_amounts(e['advances']),refunds=public_amounts(e.get('refunds',[]))))
            return {'paymentCorrections':corrections,'enquiries':enquiries,'admissionDuty':duty_active(u),'admissionDutyYear':u.get('admission_duty_year'),'divisions':catalog,'years':{y:{k:v/100 for k,v in f.items()} for y,f in config['years'].items()},'dueDay':config['dueDay'],'staff':staff,'students':students,'payments':pp,'concessions':cc,'transfers':public_amounts(tr),'expenses':public_amounts(ex),'cash':cash,'actor':username,'isAdmin':isadmin(u)}
        return read(db.transaction(read_only=True))

    @app.post('/api/fee/command')
    def command(c:Command,identity=Depends(authenticated)):
        username,u=identity
        db=database(); a=c.data; op=c.op; key=c.key
        # Limit command payloads and reject non-finite JSON before any writes.
        try: encoded=json.dumps(a,ensure_ascii=False,allow_nan=False)
        except (ValueError,TypeError): fail('Invalid command data')
        require(len(encoded.encode('utf-8'))<=100000,'Command too large',413)
        # Every operation uses an idempotency record. All monetary checks and
        # updates occur in one transaction; clients cannot set ledger state.
        @firestore.transactional
        def run(t):
            marker=ref(db,'commands',hashlib.sha256((username+'|'+key).encode()).hexdigest())
            fingerprint=hashlib.sha256(json.dumps(a,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
            current=get(staffref(db,username),t)
            require(current.get('active') and current.get('session_version',0)==u.get('session_version',0))
            prior=marker.get(transaction=t).to_dict()
            if prior:
                require(prior.get('op')==op and prior.get('fingerprint')==fingerprint,'Request key already used',409)
                return prior['result']
            result={'ok':True}
            writes=[]
            def put(r,v): writes.append((r,v,False))
            def create(r,v): writes.append((r,v,True))
            def student(for_payment=False):
                r=ref(db,'students',a.get('sid'))
                s=get(r,t)
                require(canstudent(current,s) or (for_payment and duty_student(current,s,username)))
                return r,s
            if op=='add_enquiry':
                y=yr(a.get('year')); conf=cfg(db,t)
                require(y in conf['years'],'Create the upcoming academic year first',400)
                require(isadmin(current) or (duty_active(current) and y==current.get('admission_duty_year')))
                eid=uuid4().hex
                birth=day(a['dob']) if a.get('dob') else ''
                require(not birth or birth<=today(),'Invalid birth date',400)
                e={'id':eid,'year':y,'name':txt(a.get('name'),100),'dob':birth,'parent':txt(a.get('parent'),100),'phone':txt(a.get('phone'),30),'address':txt(a.get('address',''),300,False),'class':txt(a.get('class'),40).upper(),'remarks':txt(a.get('remarks',''),300,False),'date':today(),'created_by':username,'status':'Enquiry','advances':[],'createdAt':now()}
                create(ref(db,'enquiries',eid),e);result['id']=eid
            elif op in ('refund_enquiry','cancel_enquiry'):
                require(isadmin(current),'Only Super Admin can refund or cancel enquiries')
                r=ref(db,'enquiries',a.get('id')); e=get(r,t)
                require(e['status'] in ('Enquiry','Booked','Refund pending'),'Enquiry cannot be refunded or cancelled',409)
                remaining=sum(p['amount'] for p in e['advances'])-sum(p['amount'] for p in e.get('refunds',[]))
                reason=txt(a.get('reason'),300)
                if op=='cancel_enquiry':
                    e.update(status='Refund pending' if remaining else 'Cancelled',cancel_reason=reason,cancelled_by=username,cancelled_at=now())
                    put(r,e)
                else:
                    require(e['status']=='Refund pending','Cancel booking before recording refund',409)
                    n=cents(a.get('amount'));require(n<=remaining,'Refund exceeds unreturned advance',409)
                    mode=a.get('mode');require(mode in ('Cash','Bank','UPI'),'Invalid refund mode',400)
                    owner=ident(a.get('paid_by',ADMIN)); custodian=get(staffref(db,owner),t)
                    require(custodian.get('active'),'Choose active cash custodian',400)
                    require(mode=='Cash' or owner==ADMIN,'Bank or UPI refund must use school account',400)
                    b=getcash(db,t,owner);nc,nb=net_funds(b) if owner==ADMIN else (b['balance']-b['reserved'],b['bank'])
                    require(n<=(nc if mode=='Cash' else nb),'Insufficient funds; complete cash handover first if necessary',409)
                    # Refund reverses the collection, not an operating expense.
                    b['balance' if mode=='Cash' else 'bank']-=n
                    rid='RF-'+e['year']+'-'+uuid4().hex[:16]
                    e.setdefault('refunds',[]).append({'id':uuid4().hex,'rid':rid,'amount':n,'mode':mode,'paid_by':owner,'by':username,'date':today(),'recordedAt':now(),'reason':reason,'reference':txt(a.get('reference',''),120,False)})
                    e['status']='Refunded' if n==remaining else 'Refund pending'
                    put(ref(db,'cash',owner),b);put(r,e);result['rid']=rid
            elif op in ('enquiry_advance','convert_enquiry'):
                r=ref(db,'enquiries',a.get('id')); e=get(r,t)
                require(isadmin(current) or (duty_active(current) and e['created_by']==username and e['year']==current.get('admission_duty_year')))
                require(e['status'] in ('Enquiry','Booked'),'Enquiry already converted',409)
                conf=cfg(db,t); y=e['year']; fees=conf['years'][y]
                if op=='enquiry_advance':
                    n=cents(a.get('amount')); k=a.get('fee'); mode=a.get('mode')
                    require(k in ('Admission Fee','Diary','Special Fee','Book Fee','June','March'),'Choose an admission package fee',400)
                    require(mode in ('Cash','Bank','UPI'),'Invalid payment mode',400)
                    require(n+sum(p['amount'] for p in e['advances'] if p['fee']==k)<=fees[k],'Advance exceeds fee amount',409)
                    require(len(e['advances'])<100,'Advance ledger limit reached',409)
                    rid='A-'+y+'-'+uuid4().hex[:16]
                    e['advances'].append({'id':uuid4().hex,'fee':k,'amount':n,'mode':mode,'date':today(),'by':username,'rid':rid,'recordedAt':now(),'year':y})
                    e['status']='Booked'
                    owner=username if mode=='Cash' else ADMIN
                    b=getcash(db,t,owner);b['balance' if mode=='Cash' else 'bank']+=n
                    put(ref(db,'cash',owner),b);put(r,e);result['rid']=rid
                else:
                    require(isadmin(current),'Only Super Admin can confirm admission')
                    division=division_name(a.get('division'))
                    _,catalog=division_catalog(db,t)
                    require(division in catalog.get(y,[]),'Create or select a registered division',400)
                    ad=txt(a.get('adno'),40)
                    ar=ref(db,'admissions',hashlib.sha256((y+'|'+ad.casefold()).encode()).hexdigest())
                    require(not ar.get(transaction=t).exists,'Admission number already exists',409)
                    for k in fees:
                        require(sum(p['amount'] for p in e['advances'] if p['fee']==k)<=fees[k],'Advance exceeds current fee structure; reconcile before conversion',409)
                    sid=uuid4().hex
                    payments=[dict(p,sid=sid) for p in e['advances']]
                    student={'id':sid,'year':y,'adno':ad,'name':e['name'],'division':division,'parent':e['parent'],'phone':e['phone'],'dob':e['dob'],'address':e['address'],'join':day(a.get('join')),'plan':'new','fees':dict(fees),'payments':payments,'concessions':[],'created_by':username,'enquiry_id':e['id']}
                    e.update(status='Converted',student_id=sid,converted_at=now(),converted_by=username)
                    create(ar,{'sid':sid});create(ref(db,'students',sid),student);put(r,e);result['sid']=sid
            elif op=='set_admission_duty':
                require(isadmin(current))
                target=ident(a.get('username')); tr=staffref(db,target); teacher=get(tr,t)
                require(teacher.get('active') and not isadmin(teacher),'Choose active staff',400)
                enabled=a.get('enabled')
                require(type(enabled) is bool,'Invalid duty setting',400)
                if enabled:
                    y=yr(a.get('year')); conf=cfg(db,t)
                    require(y in conf['years'],'Unknown year',400)
                    start=day(a.get('from')); end=day(a.get('until'))
                    require(start<=end and end>=today(),'Invalid duty dates',400)
                    require((date.fromisoformat(end)-date.fromisoformat(start)).days<=90,'Duty period cannot exceed 91 days',400)
                    teacher.update(admission_duty_from=start,admission_duty_until=end,admission_duty_year=y)
                else:
                    teacher.update(admission_duty_from='',admission_duty_until='',admission_duty_year='')
                put(tr,teacher)
            elif op=='add_division':
                require(isadmin(current)); y=yr(a.get('year'))
                conf,catalog=division_catalog(db,t)
                require(y in conf['years'],'Unknown year',400)
                name=division_name(a.get('division'))
                require(name not in catalog.get(y,[]),'Division already exists',409)
                catalog.setdefault(y,[]).append(name)
                conf['divisions']=catalog
                put(ref(db,'settings','config'),conf)
            elif op=='assign_teacher':
                require(isadmin(current)); y=yr(a.get('year'))
                conf,catalog=division_catalog(db,t)
                name=division_name(a.get('division'))
                require(name in catalog.get(y,[]),'Unknown division',400)
                require(y==max(conf['years']),'Teacher assignment applies to latest academic year',409)
                target=ident(a.get('username')); tr=staffref(db,target); teacher=get(tr,t)
                require(teacher.get('active') and teacher.get('teacher') and not isadmin(teacher),'Choose an active teacher',400)
                teacher['division']=name
                teacher['session_version']=teacher.get('session_version',0)+1
                put(tr,teacher)
            elif op in ('revise_monthly_fee','set_bus_fee','waive_month'):
                require(isadmin(current)); r,s=student()
                require(s.get('status','Active')!='Withdrawn','Student withdrawn',409)
                reason=txt(a.get('reason'),300)
                selected=month_range(a)
                bus=op=='set_bus_fee' or (op=='waive_month' and a.get('kind')=='bus')
                if op=='waive_month':
                    require(len(selected)==1,'Select one month for a waiver',400)
                    require(a.get('kind') in ('tuition','bus'),'Invalid fee category',400)
                    new=None
                else:
                    new=cents(a.get('amount'),True)
                    if not bus:
                        standard=cfg(db,t)['years'][s['year']]
                        require(all(new<=standard[m] for m in selected),'Revised tuition exceeds standard fee',400)
                changes={}
                for m in selected:
                    k='Bus '+m if bus else m
                    old=s['fees'].get(k,0)
                    if op=='waive_month':
                        require(k in s['fees'] and due(s,k)>0,'No outstanding fee to waive',409)
                        target=settled(s,k)
                    elif new==0 and bus:
                        target=settled(s,k)
                    else:
                        target=new
                        require(target>=settled(s,k),'Cannot reduce below amounts already paid or waived; choose later months or reconcile separately',409)
                    if old!=target:
                        s['fees'][k]=target;changes[k]={'old':old,'new':target}
                if op=='set_bus_fee':
                    route=txt(a.get('route',''),100,False); number=txt(a.get('bus',''),40,False); pickup=txt(a.get('pickup',''),100,False)
                    schedule=s.setdefault('transport',{})
                    for m in selected:
                        schedule[m]={'active':new>0,'amount':new,'route':route,'bus':number,'pickup':pickup}
                history=s.setdefault('fee_revisions',[])
                require(len(history)<150,'Revision history limit reached',409)
                history.append({'id':uuid4().hex,'op':op,'reason':reason,'from':selected[0],'until':selected[-1],'changes':changes,'by':username,'recordedAt':now()})
                put(r,s)
            elif op=='withdraw_student':
                require(isadmin(current)); r,s=student()
                require(s.get('status','Active')!='Withdrawn','Student already withdrawn',409)
                left=day(a.get('date'))
                require(s['join']<=left<=today(),'Invalid withdrawal date',400)
                reason=txt(a.get('reason'),300)
                start=int(s['year'][:4]); dt=date.fromisoformat(left)
                cutoff=(dt.year-start)*12+dt.month-6
                # Retain charges already paid or waived, including advance payments.
                # Only uncollected future monthly charges are discontinued.
                adjustments={}
                for i,m in enumerate(MONTHS):
                  for k in (m,'Bus '+m):
                    if i>cutoff and k in s['fees']:
                        old=s['fees'][k]
                        settled_amount=sum(p['amount'] for p in s['payments'] if p['fee']==k)+sum(c['amount'] for c in s['concessions'] if c['fee']==k and c['status']=='Approved')
                        s['fees'][k]=min(old,settled_amount)
                        if old>s['fees'][k]: adjustments[k]=old-s['fees'][k]
                for i,m in enumerate(MONTHS):
                    if i>cutoff and m in s.get('transport',{}): s['transport'][m]['active']=False
                s.update(status='Withdrawn',withdrawal_date=left,withdrawal_reason=reason,withdrawn_by=username,withdrawn_at=now(),withdrawal_adjustments=adjustments)
                put(r,s)
            elif op=='transfer_student':
                require(isadmin(current)); r,s=student()
                require(s.get('status','Active')!='Withdrawn','Student withdrawn',409)
                conf,catalog=division_catalog(db,t)
                name=division_name(a.get('division'))
                require(name in catalog.get(s['year'],[]),'Unknown division',400)
                s['division']=name; s['division_changed_at']=now();s['division_changed_by']=username
                put(r,s)
            elif op=='add_students':
                duty=not isadmin(current)
                require(not duty or duty_active(current))
                y=yr(a.get('year')); conf=cfg(db,t)
                require(y in conf['years'],'Academic year not found',400)
                require(not duty or y==current.get('admission_duty_year'))
                rows=a.get('rows')
                require(isinstance(rows,list) and 1<=len(rows)<=50,'Import 1–50 students at a time',400)
                require(not duty or len(rows)==1,'Duty staff may enter one admission at a time',403)
                seen=set(); prepared=[]
                catalog=conf.get('divisions',{})
                allowed=catalog.get(y,[])
                for v in rows:
                    require(isinstance(v,dict),'Invalid student',400)
                    ad=txt(v.get('adno'),40); unique=ad.casefold()
                    require(unique not in seen,'Duplicate admission number',409); seen.add(unique)
                    ar=ref(db,'admissions',hashlib.sha256((y+'|'+unique).encode()).hexdigest())
                    require(not ar.get(transaction=t).exists,'Admission number already exists',409)
                    division=division_name(v.get('division'))
                    require((not duty and not allowed) or division in allowed,'Create division before admission',400)
                    plan=v.get('plan')
                    require(plan in ('new','existing'),'Invalid fee plan',400)
                    require(not duty or plan=='new','Duty staff can register new admissions only',403)
                    sid=uuid4().hex
                    s={'id':sid,'year':y,'adno':ad,'name':txt(v.get('name'),100),'division':division,'parent':txt(v.get('parent',''),100,False),'phone':txt(v.get('phone',''),30,False),'join':day(v.get('join')),'plan':plan,'fees':{k:n for k,n in conf['years'][y].items() if plan=='new' or k in MONTHS},'payments':[],'concessions':[],'created_by':username,'admission_duty_created':duty}
                    prepared.append(sid); create(ar,{'sid':sid}); create(ref(db,'students',sid),s)
                result['ids']=prepared
            elif op=='pay':
                r,s=student(for_payment=True); lines=a.get('lines')
                require(isinstance(lines,list) and 1<=len(lines)<=len(FEES)+len(MONTHS),'Invalid payment lines',400)
                mode=a.get('mode'); require(mode in ('Cash','UPI','Bank'),'Invalid payment mode',400)
                dt=day(a.get('date')); rid='R-'+s['year']+'-'+uuid4().hex[:16]
                seen=set(); total=0
                for line in lines:
                    require(isinstance(line,dict),'Invalid payment',400)
                    k=line.get('fee'); require(isinstance(k,str) and k in s['fees'] and k not in seen,'Invalid or duplicate fee',400); seen.add(k)
                    require(canstudent(current,s) or k in ('Admission Fee','Diary','Special Fee','Book Fee','June','March'),'Admission duty payment items only',403)
                    n=cents(line.get('amount')); require(n<=due(s,k),'Payment exceeds current balance',409); total+=n
                    s['payments'].append({'id':uuid4().hex,'sid':s['id'],'year':s['year'],'fee':k,'amount':n,'mode':mode,'date':dt,'by':username,'rid':rid,'recordedAt':now()})
                require(len(s['payments'])<=500,'Student ledger limit reached',409)
                owner=username if mode=='Cash' else ADMIN
                b=getcash(db,t,owner); b['balance' if mode=='Cash' else 'bank']+=total
                put(r,s);put(ref(db,'cash',owner),b);result['rid']=rid
            elif op in ('cancel_payment','move_payment'):
                require(isadmin(current),'Only Super Admin can correct payments')
                r,s=student()
                pid=ident(a.get('id'))
                p=next((x for x in s['payments'] if x['id']==pid),None)
                require(p is not None,'Payment already corrected or not found',409)
                require(p['rid'].startswith('R-'),'Booking advances require separate reconciliation',409)
                reason=txt(a.get('reason'),300)
                audit_id=uuid4().hex
                audit={'id':audit_id,'sid':s['id'],'year':s['year'],'original':dict(p),'reason':reason,'by':username,'date':today(),'recordedAt':now(),'operation':op}
                if op=='move_payment':
                    target=a.get('fee')
                    require(p['fee'] in MONTHS and target in MONTHS and target!=p['fee'] and target in s['fees'],'Select a different tuition month',400)
                    require(s.get('status')!='Withdrawn','Withdrawn student requires manual reconciliation',409)
                    require(p['amount']<=due(s,target),'Payment exceeds destination balance',409)
                    replacement=dict(p,id=uuid4().hex,fee=target,rid='R-'+s['year']+'-'+uuid4().hex[:16])
                    s['payments'].remove(p);s['payments'].append(replacement)
                    audit['replacement']=replacement
                    result['rid']=replacement['rid']
                else:
                    require(a.get('no_money_received') is True,'Confirm that no money was received; refunds are separate',400)
                    owner=ident(a.get('owner'))
                    if p['mode']=='Cash':
                        # Cash handovers are pooled, not linked to individual receipts.
                        # Only permit the collector or a reachable accepted recipient.
                        reachable={p['by']}
                        transfers=[doc.to_dict() for doc in collection(db,'fee_transfers').stream(transaction=t)]
                        for tr in sorted(transfers,key=lambda x:x.get('resolvedAt','')):
                            if tr['status']=='Accepted' and tr['from'] in reachable and tr.get('resolvedAt','')>=p.get('recordedAt',''):
                                reachable.add(tr['to'])
                        require(owner in reachable,'Select original collector or a confirmed handover recipient',409)
                    else:
                        require(owner==ADMIN,'Bank or UPI correction must use school account',400)
                    b=getcash(db,t,owner)
                    nc,nb=net_funds(b) if owner==ADMIN else (b['balance'],b['bank'])
                    require(p['amount']<= (nc-b['reserved'] if p['mode']=='Cash' else nb),'Insufficient unreserved funds; reconcile handovers first',409)
                    b['balance' if p['mode']=='Cash' else 'bank']-=p['amount']
                    audit['owner']=owner
                    s['payments'].remove(p)
                    put(ref(db,'cash',owner),b)
                create(ref(db,'payment_corrections',audit_id),audit)
                put(r,s)
            elif op=='request_transfer':
                require(not isadmin(current))
                target=ident(a.get('to')); dest=get(staffref(db,target),t)
                require(target!=username and dest.get('active') and ((target==ADMIN and isadmin(dest)) or (dest.get('officer') and not current.get('officer'))),'Invalid cash recipient',400)
                n=cents(a.get('amount')); b=getcash(db,t,username)
                require(n<=b['balance']-b['reserved'],'Insufficient unreserved cash',409)
                y=yr(a.get('year')); require(y in cfg(db,t)['years'],'Unknown year',400)
                tid=uuid4().hex; b['reserved']+=n
                create(ref(db,'transfers',tid),{'id':tid,'from':username,'to':target,'amount':n,'year':y,'date':today(),'status':'Pending','createdAt':now()})
                put(ref(db,'cash',username),b)
            elif op in ('accept_transfer','reject_transfer'):
                r=ref(db,'transfers',a.get('id')); tr=get(r,t)
                require(tr['to']==username); require(tr['status']=='Pending','Already resolved',409)
                b=getcash(db,t,tr['from']); n=tr['amount']
                require(b['reserved']>=n and b['balance']>=n,'Inconsistent balance',409)
                b['reserved']-=n
                if op=='accept_transfer':
                    dest=getcash(db,t,username); b['balance']-=n; dest['balance']+=n
                    put(ref(db,'cash',username),dest)
                tr.update(status='Accepted' if op=='accept_transfer' else 'Rejected',resolvedAt=now(),resolvedBy=username)
                put(ref(db,'cash',tr['from']),b);put(r,tr)
            elif op=='request_concession':
                r,s=student(); k=a.get('fee'); n=cents(a.get('amount'))
                require(isinstance(k,str) and k in s['fees'] and n<=due(s,k),'Concession exceeds balance',409)
                s['concessions'].append({'id':uuid4().hex,'sid':s['id'],'year':s['year'],'fee':k,'amount':n,'reason':txt(a.get('reason'),300),'authority':txt(a.get('authority')),'obtained':txt(a.get('obtained')),'approvaldate':day(a.get('approvaldate')),'ref':txt(a.get('ref',''),200,False),'by':username,'status':'Pending','createdAt':now()})
                require(len(s['concessions'])<=200,'Concession ledger limit reached',409)
                put(r,s)
            elif op in ('approve_concession','reject_concession'):
                require(isadmin(current)); r,s=student()
                con=next((x for x in s['concessions'] if x['id']==a.get('id')),None)
                require(con is not None and con['status']=='Pending','Concession not pending',409)
                if op=='approve_concession': require(con['amount']<=due(s,con['fee']),'Concession exceeds remaining balance',409)
                con.update(status='Approved' if op=='approve_concession' else 'Rejected',verifiedAt=now(),verifiedBy=username);put(r,s)
            elif op=='expense':
                require(isadmin(current)); y=yr(a.get('year'));require(y in cfg(db,t)['years'],'Unknown year',400)
                n=cents(a.get('amount'));b=getcash(db,t,ADMIN)
                mode=a.get('mode','Cash');require(mode in ('Cash','Bank','UPI'),'Invalid expense payment mode',400)
                nc,nb=net_funds(b)
                require(n<=(nc if mode=='Cash' else nb),'Insufficient funds in selected payment mode',409)
                eid=uuid4().hex;b['spent']+=n
                field='cash_spent' if mode=='Cash' else 'bank_spent'
                b[field]=b.get(field,0)+n
                create(ref(db,'expenses',eid),{'id':eid,'year':y,'date':day(a.get('date')),'category':txt(a.get('category'),80),'amount':n,'mode':mode,'payee':txt(a.get('payee',''),120,False),'voucher':txt(a.get('voucher',''),120,False),'description':txt(a.get('description'),300),'by':username,'recordedAt':now()});put(ref(db,'cash',ADMIN),b)
            elif op in ('new_year','fee_structure','due_day'):
                require(isadmin(current)); conf=cfg(db,t)
                if op=='new_year':
                    y=yr(a.get('year')); base=yr(a.get('base'))
                    require(y not in conf['years'] and base in conf['years'],'Invalid new year',409);conf['years'][y]=dict(conf['years'][base]); conf.setdefault('divisions',{})[y]=list(conf.get('divisions',{}).get(base,[]))
                elif op=='fee_structure':
                    y=yr(a.get('year')); f=a.get('fees')
                    require(y in conf['years'] and isinstance(f,dict) and set(f)==set(FEES),'Invalid fee structure',400);conf['years'][y]={k:cents(v,True) for k,v in f.items()}
                else:
                    n=a.get('day');require(type(n) is int and 1<=n<=28,'Invalid due day',400);conf['dueDay']=n
                put(ref(db,'settings','config'),conf)
            else: fail('Unknown operation')
            for r,v,new in writes:
                if new:t.create(r,v)
                else:t.set(r,v)
            t.create(marker,{'op':op,'fingerprint':fingerprint,'result':result,'createdAt':now()})
            return result
        return run(db.transaction())
