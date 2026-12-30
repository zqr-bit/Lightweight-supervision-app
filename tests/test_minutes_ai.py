import io
import json
from app import minutes_ai


def test_protected_fields(monkeypatch):
    row = dict(description="甲部主办，乙部协办，完善采购流程管理", title="原题", source_owner="甲部",
               helper_names=["乙部"], owner_dept_id=10, helper_dept_ids=[11], due_on=None, review_hints=[])
    monkeypatch.setattr(minutes_ai.socket, "AF_UNIX", 1, raising=False)
    result = {}
    class Client:
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def settimeout(self,t): pass
        def connect(self,path): pass
        def sendall(self,data): assert json.loads(data)==[row["description"]]
        def makefile(self,*a): return io.BytesIO(json.dumps(result).encode())
    monkeypatch.setattr(minutes_ai.socket, "socket", lambda *a:Client())
    assert minutes_ai.enrich([row]) == "fallback"
    result.update(status="pending")
    assert minutes_ai.enrich([row]) == "pending"
    result.update(status="done",rows=[["乙部", "", "2027-02-01", "完善采购流程管理"]])
    assert minutes_ai.enrich([row]) == "done"
    assert row["title"]=="完善采购流程管理" and row["review_hints"]
    assert row["owner_dept_id"]==10 and row["helper_dept_ids"]==[11] and row["due_on"] is None
    result.update(rows=[["甲部","","","<script>危险内容</script>"]])
    minutes_ai.enrich([row])
    assert row["title"]=="完善采购流程管理"
    assert minutes_ai.enrich([row]*17)=="skip"

def test_offline(monkeypatch):
    monkeypatch.setattr(minutes_ai,"SOCKET","/missing/no-socket")
    assert minutes_ai.enrich([{"description":"测试"}])=="fallback"
