from app import workflow as w, minutes, jobs
from test_workflow import make_task,upload_proof
from conftest import login
import pytest

def setup_group(conn):
    conn.execute("UPDATE departments SET name='综合办公室' WHERE dept_id=12")
    conn.execute("DELETE FROM memberships WHERE dept_id=12 AND is_leader=0")
    return make_task(conn,owner_dept_id=w.DIGITAL_GROUP_ID,helper_dept_ids=[])

def test_group(conn,client):
    tid=setup_group(conn)["id"]
    def act(uid,op,v,**kw):
        return w.apply_action(conn,tid,uid,action=op,version=v,**kw)
    def route(did):
        return act('zhaomin','route_dept',1,payload={'handling_dept_id':did})
    login(client,'zhangwei')
    assert "office_id" in client.get("/tasks/new").text
    row=minutes.extract_text_candidates(conn,"会议纪要.txt","数智化工作组主办。推进全流程系统建设。")[0]
    assert row["owner_dept_id"]==w.DIGITAL_GROUP_ID
    login(client,'zhaomin')
    page=client.get(f"/tasks/{tid}")
    assert 'id="routeDept"' in page.text and 'id="assignSelect"' not in page.text
    assert "指定经办部门" in client.get("/").text
    with pytest.raises(w.AppError):act('zhaomin','assign',1,assignee_id='sunhao')
    with pytest.raises(w.AppError):act('liqiang','route_dept',1,payload={'handling_dept_id':11})
    with pytest.raises(w.AppError):route(12)
    with pytest.raises(w.AppError):route(9999)
    with pytest.raises(w.AppError):act('zhangwei','amend',1,payload={'owner_dept_id':11},note='更改主办')
    assert route(11)['version']==2
    with pytest.raises(w.AppError):route(11)
    with pytest.raises(w.AppError):act('liqiang','route_dept',2,payload={'handling_dept_id':11})
    notes=conn.execute("select * from notifications where task_id=? and status='pending'",(tid,)).fetchall()
    assert len(notes)==1 and notes[0]['recipient_id']=='liqiang'
    assert '指定经办人' in notes[0]['content']
    login(client,'liqiang')
    assert 'id="assignSelect"' in client.get(f"/tasks/{tid}").text
    act('liqiang','assign',2,assignee_id='wangfang')
    act('wangfang','report',3,note='已完成')
    act('liqiang','confirm_progress',4,note='确认')
    fid=upload_proof(conn,tid,'wangfang')
    act('wangfang','submit_close',5,note='申请闭环',file_ids=[fid])
    act('liqiang','approve_dept',6,note='同意')
    assert act('zhangwei','approve_final',7,note='复核')['stage']=='closed'
    assert w.get_task_row_or_404(conn,tid)['owner_dept_id']==11

def test_group_notice(conn):
    tid=setup_group(conn)["id"]
    row=w.get_task_row_or_404(conn,tid)
    assert w.nudge_unavailable(conn,row,'zhaomin') is None
    assert '指定经办部门' in jobs._regular_line(row)
    jobs.dispatch_pending(conn)
    msg=conn.execute("select * from notifications where task_id=? and kind='assign_todo'",(tid,)).fetchone()
    assert msg['recipient_id']=='zhaomin' and msg['status']=='sent' and '指定经办部门' in msg['content']
    conn.execute('INSERT INTO task_helpers(task_id,dept_id) VALUES (?,11)',(tid,))
    with pytest.raises(w.AppError):
        w.apply_action(conn,tid,'zhaomin',action='route_dept',version=1,payload={'handling_dept_id':11})
