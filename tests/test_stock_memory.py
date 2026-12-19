from advisor.web.db import ResearchDatabase
from advisor.web.research_sessions import ResearchSessionService, context_prompt


def test_one_stock_one_session(tmp_path):
 s=ResearchSessionService(ResearchDatabase(tmp_path/'db'))
 a=s.create('stock','300308','研究A');b=s.create('stock','300308.SZ','研究B')
 assert a['id']==b['id']
 assert len(s.list())==1


def test_memory_persists_and_loads_for_stock_only(tmp_path):
 s=ResearchSessionService(ResearchDatabase(tmp_path/'db'))
 a=s.create('stock','300308.SZ','研究');b=s.create('stock','600000.SH','另一只')
 user=s.db.add_message(a['conversation_id'],'user','长期关注现金流')
 reply=s.db.add_message(a['conversation_id'],'assistant','待核对年报')
 s.save_memory(a['id'],reply['id'],{'focus':['现金流'],'hypotheses':['增长能否持续'],'assessments':[],'evidence':[],'unresolved':['核验年报'],'next_steps':[]},'summary')
 reopened=ResearchSessionService(s.db)
 assert '现金流' in context_prompt(reopened.snapshot(a['id'],'stock','300308.SZ'))
 assert '现金流' not in context_prompt(reopened.snapshot(b['id'],'stock','600000.SH'))
 assert reopened.get(a['id'])['memory']['revision']==1


def test_each_turn_saves_memory_and_next_turn_reads_it(tmp_path):
 import json
 from advisor.web.llm import ChatService
 s=ResearchSessionService(ResearchDatabase(tmp_path/'db'));a=s.create('stock','300308','研究')
 class Secrets:
  def get(self,*args):return 'test'
 class Client:
  def __init__(self):self.chat_inputs=[];self.memory_inputs=[]
  def complete(self,profile,key,messages,**kwargs):
   if kwargs['module_name']=='research_memory':
    self.memory_inputs.append(messages)
    return json.dumps({'focus':['现金流长期记忆'],'hypotheses':[],'assessments':['尚待核验'],'evidence':[],'unresolved':['年报证据'],'next_steps':[]},ensure_ascii=False),{}
   self.chat_inputs.append(messages);return '需核验现金流',{}
 c=Client();chat=ChatService(s.db,Secrets(),tmp_path,c)
 chat.send('关注现金流','deepseek',a['conversation_id'])
 assert s.get(a['id'])['memory']['kind']=='summary'
 ChatService(s.db,Secrets(),tmp_path,c).send('继续','deepseek',a['conversation_id'])
 assert '现金流长期记忆' in c.chat_inputs[-1][0]['content']
 assert s.get(a['id'])['memory']['revision']==2


def test_memory_failure_does_not_lose_answer(tmp_path):
 from advisor.web.llm import ChatService
 s=ResearchSessionService(ResearchDatabase(tmp_path/'db'));a=s.create('stock','300308','研究')
 class Secrets:
  def get(self,*args):return 'test'
 class Client:
  def complete(self,p,k,m,**kw):
   if kw['module_name']=='research_memory':raise RuntimeError('unavailable')
   return '原始回复',{}
 result=ChatService(s.db,Secrets(),tmp_path,Client()).send('原始问题','deepseek',a['conversation_id'])
 assert result['message']['content']=='原始回复'
 memory=s.get(a['id'])['memory']
 assert memory['kind']=='pending'
 assert memory['pending_turns'][0]['user']=='原始问题'


def test_existing_duplicate_sessions_merge_without_losing_history(tmp_path):
 import json
 db=ResearchDatabase(tmp_path/'db')
 with db.connection() as c:
  for n in (1,2):
   cid=f'conv{n}';sid=f'session{n}'
   c.execute('INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)',(cid,'历史','2020','2020'))
   c.execute('INSERT INTO research_sessions(id,module,subject,title,conversation_id,questions_json,next_question,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',(sid,'stock','300308.SZ','历史',cid,json.dumps([{'id':'Q1','text':f'问题{n}'}]),2,'2020','2020'))
   c.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",(cid,'user',f'消息{n}','2020'))
 s=ResearchSessionService(db)
 assert len(s.list())==1
 a=s.get('session2');assert a['id']=='session1'
 assert len(a['questions'])==2
 assert len(s.snapshot(a['id'],'stock','300308.SZ')['messages'])==2
