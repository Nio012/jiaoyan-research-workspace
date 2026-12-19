from pathlib import Path
import pytest
from advisor.web.db import ResearchDatabase


def service(tmp_path):
    from advisor.web.research_sessions import ResearchSessionService
    return ResearchSessionService(ResearchDatabase(tmp_path/'db.sqlite'))


def test_sessions_keep_questions_across_turns_and_do_not_mix_stocks(tmp_path):
    s=service(tmp_path)
    a=s.create('stock', '300308.SZ', '中际研究')
    s.add_question(a['id'], '订单能转成现金流吗？')
    s.add_question(a['id'], '订单能转成现金流吗？')
    s.db.add_message(a['conversation_id'], 'user', '还要比较资本开支')
    ctx=s.snapshot(a['id'], 'stock', '300308.SZ')
    assert len(ctx['questions'])==1
    assert ctx['messages'][0]['content']=='还要比较资本开支'
    with pytest.raises(ValueError,match='标的'):
        s.snapshot(a['id'],'stock','600000.SH')
    s2=service(tmp_path)
    assert s2.get(a['id'])['questions'][0]['text']=='订单能转成现金流吗？'


def test_question_ids_stable_when_editor_changes_question_list(tmp_path):
    s=service(tmp_path); a=s.create('stock','300308.SZ','研究')
    s.set_questions(a['id'],['问题甲','问题乙'])
    before=s.get(a['id'])['questions']
    s.set_questions(a['id'],['问题乙','问题丙'])
    after=s.get(a['id'])['questions']
    assert after[0]['id']==before[1]['id']
    assert after[1]['id'] not in [q['id'] for q in before]


def test_report_question_check_does_not_claim_missing_answer_is_complete():
    from advisor.web.research_sessions import question_coverage
    result=question_coverage('### Q1：现金流\n现金流尚待核验。',{'questions':[{'id':'Q1','text':'现金流如何'},{'id':'Q2','text':'订单如何'}]})
    assert result[0]['status']=='section_present'
    assert result[1]['status']=='unanswered'


def test_evidence_snapshot_is_immutable_after_upload_changes(tmp_path):
    from advisor.web.research_evidence import freeze_documents, verify_documents
    source=tmp_path/'input.txt'; source.write_text('真实原文')
    package={'documents':[{'path':str(source),'file':'input.txt','source_origin':'upload'}]}
    frozen=freeze_documents(package,tmp_path/'sealed')
    source.write_text('修改后的资料')
    assert Path(frozen['documents'][0]['path']).read_text()=='真实原文'
    assert frozen['documents'][0]['sha256']
    verify_documents(frozen)
    Path(frozen['documents'][0]['path']).write_text('被破坏')
    with pytest.raises(ValueError,match='校验'):
        verify_documents(frozen)


def test_collection_seals_questions_and_documents_with_source_data(tmp_path):
    from advisor.web.information_collection import InformationCollectionService
    db=ResearchDatabase(tmp_path/'db.sqlite')
    run=db.create_research_run(module='stock',subject={'stock_code':'300308.SZ'},request_payload={})
    collector=InformationCollectionService(db,providers={})
    extra={'requirement_key':'research.context','data_type':'研究问题','normalized_payload':{'questions':[{'id':'Q1','text':'为什么'}]}}
    snap=collector.collect(run_id=run['id'],module='stock',subject=run['subject'],mode='unified',focus='',context_items=[extra])
    item=next(i for i in snap['items'] if i['requirement_key']=='research.context')
    assert item['normalized_payload']['questions'][0]['id']=='Q1'
    assert snap['status']=='sealed'


def test_chat_uses_bound_session_questions_instead_of_unrelated_reports(tmp_path):
    from advisor.web.llm import ChatService
    s=service(tmp_path);a=s.create('stock','300308.SZ','中际')
    s.add_question(a['id'],'资本开支与现金流的关系')
    class Secrets:
        def get(self, key): return 'test'
    class Client:
        supports_mock_fallback=True
        def complete(self,profile,key,messages,**kwargs):
            if kwargs.get('module_name')=='research_chat': self.messages=messages
            return '讨论结论',{}
    client=Client()
    (tmp_path/'config').mkdir()
    (tmp_path/'config/research_prompt.md').write_text('基础研究要求')
    chat=ChatService(s.db,Secrets(),tmp_path,client)
    result=chat.send('继续分析','deepseek',a['conversation_id'])
    assert '资本开支与现金流的关系' in client.messages[0]['content']
    assert result['conversation_id']==a['conversation_id']


def test_web_app_freezes_session_for_analysis_and_records_report(tmp_path):
    from advisor.web.server import AdvisorWebApp
    from advisor.web.information_collection import InformationCollectionService
    db=ResearchDatabase(tmp_path/'db.sqlite')
    class Secrets:
        def get(self,key): return None
        def get_data_source(self,key): return None
        def has(self,key): return False
    app=AdvisorWebApp(tmp_path,db,Secrets())
    session=app.sessions.create('stock','300308.SZ','中际研究')
    app.sessions.add_question(session['id'],'为什么经营现金流下降？')
    app._collector_for=lambda module:InformationCollectionService(db,providers={})
    captured={}
    def generate(request,snapshot):
        captured.update(request=request,snapshot=snapshot)
        return {'id':'r1','report_markdown':'### Q1：现金流\n尚缺少年报。'}
    app.stocks.generate_from_snapshot=generate
    run=app._execute_research('stock',{'stock_code':'300308.SZ','profile_id':'deepseek','session_id':session['id']})
    from advisor.web.research_sessions import snapshot_context
    ctx=snapshot_context(captured['snapshot'])
    assert ctx['questions'][0]['text']=='为什么经营现金流下降？'
    assert snapshot_context(captured['snapshot'],'research.documents')['frozen']
    assert app.sessions.snapshot(session['id'],'stock','300308.SZ')['previous_report'].startswith('### Q1')


def test_stock_report_consumes_frozen_documents_and_questions(tmp_path):
    from test_stock_deep_dive import make_root, ProfileCaptureLLM, FakeAStockDataConnector, FakeQuoteConnector
    from advisor.web.stock_deep_dive import StockDeepDiveService
    from advisor.web.research_evidence import freeze_documents
    from advisor.web.secrets import MemorySecretStore
    root=make_root(tmp_path);db=ResearchDatabase(root/'db.sqlite');client=ProfileCaptureLLM()
    svc=StockDeepDiveService(root,db,MemorySecretStore(),client=client,stock_data_connector=FakeAStockDataConnector(),quote_connector=FakeQuoteConnector())
    frozen=freeze_documents(svc._cninfo_cache('300308.SZ'),root/'frozen')
    (root/'data_cache/cninfo/300308/2025_annual.txt').write_text('后来的错误改动')
    snap={'id':'snapshot-test','status':'sealed','items':[
        {'requirement_key':'research.context','normalized_payload':{'id':'session-test','questions':[{'id':'Q1','text':'订单如何转化现金流？'}]}},
        {'requirement_key':'research.documents','normalized_payload':frozen}], 'data_gaps':[]}
    report=svc.generate_from_snapshot({'stock_code':'300308.SZ','profile_id':'deepseek'},snap)
    text='\n'.join(m['content'] for m in client.messages)
    assert '订单如何转化现金流？' in text
    assert '后来的错误改动' not in text
    assert '2025年年报' in text
    assert report['report_json']['question_coverage'][0]['status']=='unanswered'
    assert '待回答' in report['report_markdown']
