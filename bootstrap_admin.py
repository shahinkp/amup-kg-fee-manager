"""Run once in authenticated Cloud Shell; never put the password in a file or command."""
from getpass import getpass
from main import database, collection, hash_password, normalize_username, utcnow

username = normalize_username(input('Super Admin username: '))
name = input('Display name: ').strip() or 'Super Admin'
p = getpass('Password (12–128 characters): ')
if p != getpass('Confirm password: '):
    raise SystemExit('Passwords do not match')
record = hash_password(p) | {'name':name,'role':'super_admin','teacher':False,'officer':False,'division':'','active':True,'session_version':0,'created_at':utcnow()}
collection(database(),'staff').document(username).create(record)
print('Staging Super Admin created. No password has been printed.')
