from app import minutes

def test_responsibility_units(conn):
    units = ["上海金开新能供应链管理有限公司", "贵州毕节超超临界高效火电专项工作组",
             "数字科技部", "党委办公室（综合办公室）", *minutes.COMPUTE_UNITS]
    for i, name in enumerate(units, 700000):
        conn.execute("INSERT INTO departments(dept_id,name) VALUES (?,?)",(i,name))
    def item(name):
        return minutes.extract_text_candidates(conn, "纪要.txt", name+"主办。推进相关管理工作。")[0]
    assert item("供应链子公司")["owner_dept_id"] == 700000
    assert item("火电工作组")["owner_dept_id"] == 700001
    assert minutes.helper_analysis(conn, "智算子公司主办，火电工作组协办。")["matched_helpers"]==[700001]
    for name in ("智算子公司", minutes.COMPUTE_COMPANY):
        row=item(name)
        assert row["owner_dept_id"] is None and row["owner_unit"]==minutes.COMPUTE_COMPANY
        assert set(row["owner_options"])==set(range(700004,700008))
    row=item("数智化工作组")
    from app import workflow
    assert row["owner_dept_id"] == workflow.DIGITAL_GROUP_ID
    conn.execute("UPDATE departments SET active=0 WHERE dept_id=700003")
    row=item("数智化工作组")
    assert row["owner_dept_id"] is None and "党委办公室" in row["review_hints"][0]
    conn.execute("INSERT INTO departments(dept_id,name) VALUES (?,?)",(700008,units[0]))
    assert item("供应链子公司")["owner_dept_id"] is None
