import os, tempfile, importlib, json, sys
from pathlib import Path
from fastapi.testclient import TestClient

root=Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
tmp=tempfile.TemporaryDirectory()
os.environ['PDA_DB_PATH']=str(Path(tmp.name)/'test.db')
os.environ['PDA_SECRET_PATH']=str(Path(tmp.name)/'secret.key')
os.environ['PDA_BACKUP_DIR']=str(Path(tmp.name)/'backups')
os.environ['PDA_CERT_DIR']=str(Path(tmp.name)/'certs')
os.environ['PDA_DISABLE_SCHEDULER']='1'
import app as target
importlib.reload(target)

def login(client,user,password):
    r=client.post('/api/auth/login',json={'username':user,'password':password});assert r.status_code==200,r.text

def required_modifiers(product):
    return [group['options'][0]['id'] for group in product.get('modifier_groups',[]) if group['required']]

def run():
  with TestClient(target.app) as waiter, TestClient(target.app) as admin, TestClient(target.app) as register:
    login(waiter,'waiter1','1234');login(admin,'admin','admin123');login(register,'register','register123')
    assert register.get('/register').status_code==200
    assert register.get('/api/bootstrap').status_code==403
    assert admin.get('/admin').headers.get('x-frame-options')=='DENY'
    assert admin.get('/api/admin/overview').json()['system']['database']['ok'] is True
    boot=waiter.get('/api/bootstrap').json();assert len(boot['tables'])==28;assert boot['tables'][-1]['name']=='MANOS';table=boot['tables'][0];product=next(p for c in boot['menu'] for p in c['products'] if p['available'])
    overview=admin.get('/api/admin/overview').json();assert len([u for u in overview['users'] if u['role']=='waiter'])==6
    r=waiter.post(f"/api/tables/{table['id']}/open",json={'guest_count':3,'request_id':'open-1','expected_version':table['version']});assert r.status_code==200,r.text;oid=r.json()['order_id']
    waiter1_id=next(u['id'] for u in overview['users'] if u['username']=='waiter1')
    blocked_delete=admin.request('DELETE',f'/api/admin/users/{waiter1_id}',json={'reason':'staff profile cleanup'});assert blocked_delete.status_code==409,blocked_delete.text
    token='item-1';payload={'product_id':product['id'],'quantity':2,'notes':'χωρίς πάγο','modifier_option_ids':required_modifiers(product),'client_token':token}
    a=waiter.post(f'/api/orders/{oid}/items',json=payload);assert a.status_code==200,a.text
    b=waiter.post(f'/api/orders/{oid}/items',json=payload);assert b.json().get('duplicate') is True
    order=waiter.get(f'/api/orders/{oid}').json()
    with admin.websocket_connect('/ws') as ws:
      assert ws.receive_json()['event']=='connected'
      s=waiter.post(f'/api/orders/{oid}/submit',json={'request_id':'submit-1','expected_version':order['version']});assert s.status_code==200,s.text
      event=ws.receive_json();assert event['event']=='order_submitted'
    order=admin.get(f'/api/orders/{oid}').json();item=next(i for i in order['items'] if i['status']=='submitted')
    assert admin.post(f"/api/order-items/{item['id']}/status",json={'status':'preparing','expected_version':item['version']}).status_code==200
    register_queue=register.get('/api/register/orders');assert register_queue.status_code==200 and register_queue.json()
    prepared_item=next(i for i in register_queue.json()[0]['items'] if i['id']==item['id'])
    with waiter.websocket_connect('/ws') as waiter_ws:
      assert waiter_ws.receive_json()['event']=='connected'
      ready=register.post(f"/api/order-items/{item['id']}/status",json={'status':'ready','expected_version':prepared_item['version'],'request_id':'ready-1'});assert ready.status_code==200,ready.text
      ready_event=waiter_ws.receive_json();assert ready_event['event']=='item_status' and ready_event['data']['status']=='ready' and ready_event['data']['waiter_id']==waiter1_id
    assert waiter.post(f'/api/orders/{oid}/items',json={'product_id':product['id'],'quantity':1,'notes':'','modifier_option_ids':required_modifiers(product),'client_token':'item-2'}).status_code==200
    order=waiter.get(f'/api/orders/{oid}').json();assert waiter.post(f'/api/orders/{oid}/submit',json={'request_id':'submit-2','expected_version':order['version']}).status_code==200
    order=waiter.get(f'/api/orders/{oid}').json();assert waiter.post(f'/api/orders/{oid}/split',json={'mode':'equal','parts':2,'groups':[],'expected_version':order['version'],'request_id':'split-1'}).status_code==200
    boot=waiter.get('/api/bootstrap').json();table=next(t for t in boot['tables'] if t['id']==table['id'])
    assert waiter.post(f"/api/tables/{table['id']}/request-bill",json={'request_id':'bill-1','expected_version':table['version']}).status_code==200
    boot=waiter.get('/api/bootstrap').json();table=next(t for t in boot['tables'] if t['id']==table['id'])
    due=waiter.get(f'/api/orders/{oid}').json()['totals']['balance_cents'];cash=due//2;card=due-cash
    mismatch=waiter.post(f"/api/tables/{table['id']}/pay-close",json={'payment_lines':[{'method':'cash','amount_cents':due-1}],'request_id':'pay-bad','expected_version':table['version']});assert mismatch.status_code==422,mismatch.text
    close=waiter.post(f"/api/tables/{table['id']}/pay-close",json={'payment_lines':[{'method':'cash','amount_cents':cash},{'method':'card','amount_cents':card}],'amount_tendered_cents':cash+500,'tip_cents':200,'request_id':'pay-1','expected_version':table['version']});assert close.status_code==200,close.text;assert close.json()['change_due_cents']==500
    closed_table=next(t for t in waiter.get('/api/bootstrap').json()['tables'] if t['id']==table['id'])
    denied=waiter.post(f"/api/tables/{table['id']}/reopen",json={'request_id':'reopen-bad','expected_version':closed_table['version'],'reason':'payment correction','manager_username':'admin','manager_password':'wrong'});assert denied.status_code==403,denied.text
    reopened=waiter.post(f"/api/tables/{table['id']}/reopen",json={'request_id':'reopen-1','expected_version':closed_table['version'],'reason':'payment correction','manager_username':'admin','manager_password':'admin123'});assert reopened.status_code==200,reopened.text
    reopened_table=next(t for t in waiter.get('/api/bootstrap').json()['tables'] if t['id']==table['id'])
    close_again=waiter.post(f"/api/tables/{table['id']}/pay-close",json={'method':'card','request_id':'pay-2','expected_version':reopened_table['version']});assert close_again.status_code==200,close_again.text
    receipt=waiter.get(f'/receipt/{oid}');assert receipt.status_code==200;assert 'MTK-' in receipt.text;assert 'Πληρωμές' in receipt.text;assert 'Εκτύπωση' in receipt.text
    export=admin.get('/api/admin/exports/orders.xlsx');assert export.status_code==200,export.text;assert export.content[:2]==b'PK';assert 'spreadsheetml' in export.headers.get('content-type','');assert '.xlsx' in export.headers.get('content-disposition','')
    # Summary count cells must be integer style (4), while money cells use currency style (2).
    import io, zipfile, re
    with zipfile.ZipFile(io.BytesIO(export.content)) as workbook_zip:
      summary_xml=workbook_zip.read('xl/worksheets/sheet1.xml').decode('utf-8')
    assert re.search(r'<c r="B3" t="n" s="4"><v>1</v></c>',summary_xml),summary_xml
    assert re.search(r'<c r="B5" t="n" s="2">',summary_xml),summary_xml
    status_row=re.search(r'<c r="B11" t="n" s="4"><v>1</v></c>',summary_xml);assert status_row,summary_xml
    logs=admin.get('/api/admin/system/logs.txt');assert logs.status_code==200,logs.text;assert '.txt' in logs.headers.get('content-disposition','');assert 'DATABASE AUDIT LOG' in logs.text;assert 'APPLICATION LOG FILES' in logs.text;assert 'password hashes' in logs.text.lower()
    # Delete a server profile: it disappears from admin/login but historical data remains possible.
    users=admin.get('/api/admin/overview').json()['users'];delete_target=next(u for u in users if u['username']=='waiter6')
    deleted=admin.request('DELETE',f"/api/admin/users/{delete_target['id']}",json={'reason':'staff profile cleanup'});assert deleted.status_code==200,deleted.text
    users_after=admin.get('/api/admin/overview').json()['users'];assert not any(u['id']==delete_target['id'] for u in users_after)
    assert 'Μαριος' not in admin.get('/login').text
    assert admin.get('/api/admin/overview').json()['system']['database']['ok'] is True
    integrity=admin.post('/api/admin/system/integrity-check');assert integrity.status_code==200 and integrity.json()['ok']
    backup=admin.post('/api/admin/system/backup');assert backup.status_code==200,backup.text;backup_name=backup.json()['filename'];assert (Path(os.environ['PDA_BACKUP_DIR'])/backup_name).exists()
    health=admin.get('/api/admin/system/health').json();assert health['last_backup']['filename']==backup_name;assert health['session_hours']==12
    restore=admin.post('/api/admin/system/restore',json={'filename':backup_name,'admin_password':'admin123'});assert restore.status_code==200,restore.text
    assert admin.get('/api/admin/overview').status_code==401
    login(admin,'admin','admin123')
    # Re-run database initialization, simulating server restart. Saved closed order must remain.
    target.init_db();overview=admin.get('/api/admin/overview').json();assert any(o['id']==oid for o in overview['closed_orders'])
    assert Path(os.environ['PDA_DB_PATH']).exists()
    stored=target.row("SELECT password_hash FROM users WHERE username='admin'")['password_hash'];assert stored.startswith('scrypt$')
    attacker=TestClient(target.app)
    for i in range(5):
      bad=attacker.post('/api/auth/login',json={'username':'nobody','password':'wrong'},headers={'x-forwarded-for':'10.10.10.99'});assert bad.status_code==401,bad.text
    locked=attacker.post('/api/auth/login',json={'username':'nobody','password':'wrong'},headers={'x-forwarded-for':'10.10.10.99'});assert locked.status_code==429,locked.text
    attacker.close()
    print(json.dumps({'ok':True,'tables':27,'waiters':6,'receipt':True,'excel_export':True,'excel_summary_fixed':True,'server_delete':True,'support_logs_txt':True,'order_id':oid,'closed_orders':len(overview['closed_orders'])},ensure_ascii=False))
if __name__=='__main__':run()
