"""Tests for the pilot ledger. Fake storage is not a Firestore integration test."""
import unittest
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from copy import deepcopy
from uuid import uuid4
import fee_api as f

class Snapshot:
    def __init__(self,data,id):
        self.data=deepcopy(data);self.id=id;self.exists=data is not None
    def to_dict(self):return deepcopy(self.data)

class Ref:
    def __init__(self,db,group,key):self.db=db;self.group=group;self.key=key
    def get(self,transaction=None):return Snapshot(self.db.data.get((self.group,self.key)),self.key)

class Group:
    def __init__(self,db,group,filters=()):self.db=db;self.group=group;self.filters=filters
    def document(self,key):return Ref(self.db,self.group,key)
    def where(self,filter):return Group(self.db,self.group,self.filters+((filter.field_path,filter.value),))
    def stream(self,transaction=None):
        return [Snapshot(v,k) for (g,k),v in self.db.data.items() if g==self.group and all(v.get(a)==b for a,b in self.filters)]

class Transaction:
    def __init__(self,db):self.db=db;self.writes=[]
    def set(self,r,v):self.writes.append((r,deepcopy(v),False))
    def create(self,r,v):self.writes.append((r,deepcopy(v),True))
    def commit(self):
        for r,v,new in self.writes:
            if new and (r.group,r.key) in self.db.data:raise AssertionError('Duplicate create')
            self.db.data[(r.group,r.key)]=v

class DB:
    def __init__(self):self.data={}
    def transaction(self,**kwargs):return Transaction(self)

def fake_transactional(fn):
    def run(t):
        result=fn(t);t.commit();return result
    return run

class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.patch=patch.object(f.firestore,'transactional',fake_transactional);self.patch.start();self.addCleanup(self.patch.stop)
        self.db=DB();self.actor='admin'
        self.db.data[('staff','admin')]={'name':'Admin','role':'super_admin','active':True,'session_version':0,'teacher':False,'officer':False,'division':''}
        self.db.data[('staff','alice')]={'name':'Test A','role':'teacher','active':True,'session_version':0,'teacher':True,'officer':False,'division':'LKG A'}
        self.db.data[('staff','bob')]={'name':'Test B','role':'teacher','active':True,'session_version':0,'teacher':True,'officer':True,'division':'LKG B'}
        self.app=FastAPI()
        f.install(self.app,lambda:self.db,lambda db,g:Group(db,g),lambda:(self.actor,self.db.data[('staff',self.actor)]))
        self.client=TestClient(self.app)
    def command(self,op,data,key=None):
        return self.client.post('/api/fee/command',json={'op':op,'data':data,'key':key or uuid4().hex})
    def student(self,division='LKG A',adno='T1'):
        self.actor='admin'
        r=self.command('add_students',{'year':'2026-27','rows':[{'adno':adno,'name':'Fictional','division':division,'join':'2026-06-01','plan':'new'}]})
        self.assertEqual(r.status_code,200,r.text);return r.json()['ids'][0]
    def payment(self,sid,n=100,key=None):
        return self.command('pay',{'sid':sid,'lines':[{'fee':'June','amount':n}],'date':'2026-06-01','mode':'Cash'},key)
    def state(self):return self.client.get('/api/fee/state').json()
    def test_payment_and_idempotency(self):
        sid=self.student();self.actor='alice';key=uuid4().hex
        a=self.payment(sid,100,key);self.assertEqual(a.status_code,200,a.text)
        b=self.payment(sid,100,key);self.assertEqual(a.json(),b.json())
        self.assertEqual(self.state()['cash']['alice']['balance'],100)
        self.assertEqual(self.payment(sid,451).status_code,409)
        self.assertEqual(self.payment(sid,200,key).status_code,409)
    def test_class_scope_and_dual_role(self):
        a=self.student();b=self.student('LKG B','T2')
        self.actor='alice';self.assertEqual(self.payment(b).status_code,403)
        self.assertEqual([s['id'] for s in self.state()['students']],[a])
        self.actor='bob';self.assertEqual(self.payment(b).status_code,200)
        self.assertEqual([s['id'] for s in self.state()['students']],[b])
        self.assertNotIn('bank',self.state()['cash']['admin'])
    def test_handover_acceptance(self):
        sid=self.student();self.actor='alice';self.assertEqual(self.payment(sid,550).status_code,200)
        self.assertEqual(self.command('request_transfer',{'to':'bob','amount':550,'year':'2026-27'}).status_code,200)
        s=self.state();tid=s['transfers'][0]['id'];self.assertEqual(s['cash']['alice']['balance'],550)
        self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,403)
        self.actor='bob';self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,200)
        self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,409)
        s=self.state();self.assertEqual(s['cash']['alice']['balance'],0);self.assertEqual(s['cash']['bob']['balance'],550)
        self.assertEqual(self.command('request_transfer',{'to':'admin','amount':550,'year':'2026-27'}).status_code,200)
        tid=next(t['id'] for t in self.state()['transfers'] if t['to']=='admin')
        self.actor='admin';self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,200)
        self.assertEqual(self.state()['cash']['bob']['balance'],0)
        self.assertEqual(self.state()['cash']['admin']['balance'],550)
    def test_direct_handover_and_expense(self):
        sid=self.student();self.actor='alice';self.assertEqual(self.payment(sid,200).status_code,200)
        self.assertEqual(self.command('request_transfer',{'to':'admin','amount':200,'year':'2026-27'}).status_code,200)
        tid=self.state()['transfers'][0]['id'];self.actor='admin'
        self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,200)
        self.assertEqual(self.state()['cash']['alice']['balance'],0)
        x={'year':'2026-27','date':'2026-06-01','category':'Books','amount':150,'description':'Test'}
        self.assertEqual(self.command('expense',x).status_code,200)
        self.assertEqual(self.command('expense',x).status_code,409)
    def test_concession(self):
        sid=self.student();self.actor='alice'
        x={'sid':sid,'fee':'Admission Fee','amount':3000,'reason':'Test','authority':'Test authority','obtained':'Test staff','approvaldate':'2026-06-01'}
        self.assertEqual(self.command('request_concession',x).status_code,200)
        cid=self.state()['concessions'][0]['id']
        self.assertEqual(self.command('approve_concession',{'sid':sid,'id':cid}).status_code,403)
        self.actor='admin';self.assertEqual(self.command('approve_concession',{'sid':sid,'id':cid}).status_code,200)
        self.assertEqual(self.state()['concessions'][0]['status'],'Approved')

    def test_division_management(self):
        sid=self.student()
        self.assertEqual(self.command('add_division',{'year':'2026-27','division':'UKG C'}).status_code,200)
        self.assertIn('LKG A',self.state()['divisions']['2026-27'])
        self.assertIn('UKG C',self.state()['divisions']['2026-27'])
        self.assertEqual(self.payment(sid,100).status_code,200)
        self.assertEqual(self.command('transfer_student',{'sid':sid,'division':'UKG C'}).status_code,200)
        self.assertEqual(self.state()['students'][0]['division'],'UKG C')
        self.assertEqual(self.state()['payments'][0]['amount'],100)
        self.assertEqual(self.command('assign_teacher',{'year':'2026-27','division':'UKG C','username':'alice'}).status_code,200)
        self.actor='alice'
        self.assertEqual(self.state()['students'][0]['id'],sid)
        self.assertEqual(self.command('add_division',{'year':'2026-27','division':'UKG D'}).status_code,403)
    def test_net_expense_balances(self):
        sid=self.student()
        self.assertEqual(self.payment(sid,550).status_code,200)
        x={'year':'2026-27','date':'2026-06-01','category':'Books','amount':100,'description':'Test','mode':'Cash'}
        self.assertEqual(self.command('expense',x).status_code,200)
        self.assertEqual(self.state()['cash']['admin']['balance'],450)
        self.assertEqual(self.command('expense',dict(x,mode='Bank')).status_code,409)
        self.assertEqual(f.net_funds({'balance':550000,'bank':0,'spent':100000}), (450000,0))


    def test_admission_duty_cash_and_revocation(self):
        old=self.student('LKG B','OLD')
        self.assertEqual(self.command('add_division',{'year':'2026-27','division':'UKG A'}).status_code,200)
        row={'adno':'NEW','name':'Fictional admission','division':'UKG A','join':f.today(),'plan':'new'}
        payload={'year':'2026-27','rows':[row]}
        self.actor='alice'
        self.assertEqual(self.command('add_students',payload).status_code,403)
        self.actor='admin'
        duty={'username':'alice','year':'2026-27','enabled':True,'from':f.today(),'until':f.today()}
        self.assertEqual(self.command('set_admission_duty',duty).status_code,200)
        self.actor='alice'
        r=self.command('add_students',payload);self.assertEqual(r.status_code,200,r.text)
        sid=r.json()['ids'][0]
        self.assertEqual(self.payment(old).status_code,403)
        self.assertEqual(self.command('pay',{'sid':sid,'lines':[{'fee':'Admission Fee','amount':3000},{'fee':'June','amount':550}],'date':f.today(),'mode':'Cash'}).status_code,200)
        self.assertEqual(self.command('pay',{'sid':sid,'lines':[{'fee':'July','amount':550}],'date':f.today(),'mode':'Cash'}).status_code,403)
        self.assertEqual(self.state()['cash']['alice']['balance'],3550)
        self.assertEqual(self.command('request_transfer',{'to':'admin','amount':3550,'year':'2026-27'}).status_code,200)
        tid=self.state()['transfers'][0]['id']
        self.actor='admin'
        self.assertEqual(self.state()['cash']['alice']['balance'],3550)
        self.assertEqual(self.command('set_admission_duty',dict(duty,enabled=False)).status_code,200)
        self.actor='alice'
        self.assertEqual(self.payment(sid).status_code,403)
        self.assertEqual(self.state()['cash']['alice']['balance'],3550)
        self.actor='admin'
        self.assertEqual(self.command('accept_transfer',{'id':tid}).status_code,200)
        self.assertEqual(self.state()['cash']['alice']['balance'],0)
        self.assertEqual(self.state()['cash']['admin']['balance'],3550)


    def test_enquiry_advance_conversion(self):
        self.assertEqual(self.command('new_year',{'year':'2027-28','base':'2026-27'}).status_code,200)
        self.assertEqual(self.command('add_division',{'year':'2027-28','division':'LKG A'}).status_code,200)
        r=self.command('add_enquiry',{'year':'2027-28','name':'Fictional','parent':'Test parent','phone':'0000000000','class':'LKG'})
        self.assertEqual(r.status_code,200,r.text)
        eid=r.json()['id']
        self.assertEqual(len(self.state()['students']),0)
        key=uuid4().hex
        payment={'id':eid,'fee':'Admission Fee','amount':1000,'mode':'Cash'}
        self.assertEqual(self.command('enquiry_advance',payment,key).status_code,200)
        self.assertEqual(self.command('enquiry_advance',payment,key).status_code,200)
        self.assertEqual(self.state()['cash']['admin']['balance'],1000)
        self.assertEqual(self.command('convert_enquiry',{'id':eid,'division':'LKG A','adno':'NEW2027','join':'2027-06-01'}).status_code,200)
        st=self.state()
        self.assertEqual(len(st['students']),1)
        self.assertEqual(st['payments'][0]['amount'],1000)
        self.assertEqual(st['cash']['admin']['balance'],1000)
        self.assertEqual(st['enquiries'][0]['status'],'Converted')
        self.assertEqual(self.command('enquiry_advance',payment).status_code,409)


    def test_fee_revision_bus_and_withdrawal(self):
        sid=self.student()
        self.assertEqual(self.payment(sid,550).status_code,200)
        self.assertEqual(self.command('revise_monthly_fee',{'sid':sid,'from':'August','until':'March','amount':300,'reason':'Financial difficulty'}).status_code,200)
        st=self.state()['students'][0]
        self.assertEqual(st['fees']['June'],550)
        self.assertEqual(st['fees']['August'],300)
        self.assertEqual(self.command('waive_month',{'sid':sid,'kind':'tuition','from':'September','until':'September','reason':'Absent'}).status_code,200)
        self.assertEqual(self.command('set_bus_fee',{'sid':sid,'from':'June','until':'March','amount':800,'reason':'Transport','route':'A'}).status_code,200)
        self.assertEqual(self.command('pay',{'sid':sid,'lines':[{'fee':'Bus June','amount':800}],'date':f.today(),'mode':'Cash'}).status_code,200)
        self.assertEqual(self.command('set_bus_fee',{'sid':sid,'from':'October','until':'March','amount':0,'reason':'Stopped transport'}).status_code,200)
        with patch.object(f,'today',return_value='2026-10-15'):
            self.assertEqual(self.command('withdraw_student',{'sid':sid,'date':'2026-10-15','reason':'Transfer'}).status_code,200)
        st=self.state()['students'][0]
        self.assertEqual(st['status'],'Withdrawn')
        self.assertEqual(st['fees']['September'],0)
        self.assertEqual(st['fees']['November'],0)
        self.assertEqual(st['fees']['Bus June'],800)
        self.assertEqual(self.state()['cash']['admin']['balance'],1350)

    def test_refund_cash_and_idempotency(self):
        r=self.command('add_enquiry',{'year':'2026-27','name':'Test','parent':'Test parent','phone':'0000000000','class':'LKG'})
        self.assertEqual(r.status_code,200,r.text)
        eid=r.json()['id']
        self.assertEqual(self.command('enquiry_advance',{'id':eid,'fee':'Admission Fee','amount':1000,'mode':'Cash'}).status_code,200)
        self.assertEqual(self.command('cancel_enquiry',{'id':eid,'reason':'Cancelled'}).status_code,200)
        a={'id':eid,'amount':400,'mode':'Cash','paid_by':'admin','reason':'Partial return'}
        key=uuid4().hex
        self.assertEqual(self.command('refund_enquiry',a,key).status_code,200)
        self.assertEqual(self.command('refund_enquiry',a,key).status_code,200)
        self.assertEqual(self.state()['cash']['admin']['balance'],600)
        self.assertEqual(self.command('refund_enquiry',dict(a,amount=601)).status_code,409)
        self.assertEqual(self.command('refund_enquiry',dict(a,amount=600)).status_code,200)
        self.assertEqual(self.state()['cash']['admin']['balance'],0)
        self.assertEqual(self.state()['enquiries'][0]['status'],'Refunded')

    def test_money(self):
        self.assertEqual(f.cents('0.01'),1)
        for v in ('NaN','1.001',-1,0):
            with self.assertRaises(HTTPException):f.cents(v)

if __name__=='__main__':unittest.main()
