"""Versioned summaries; failed summarization retains lossless pending turn records."""
import json
import threading
from collections import defaultdict

SESSION_LOCKS=defaultdict(threading.RLock)
FIELDS=('focus','hypotheses','assessments','evidence','unresolved','next_steps')
POLICY='''你是研究记忆整理器。客观、中立、批判性：检查证据、反证和竞争性解释，不迎合用户，不把用户确信当成事实。不把股价上涨当逻辑验证，也不把下跌默认解释成洗盘。
合并已有长期记忆与本轮讨论，保留未解决问题、重要关注点、观点变化与失效条件。覆盖已纠正的旧判断时明确记录更正原因；无出处的结论只作为待验证判断。证据引用保留文件/页码/日期，没有引用不得编造。
输出 JSON 对象，六个字段均为字符串数组：focus（关注点），hypotheses（用户假设，标明待验证），assessments（历史分析判断及不确定性），evidence（讨论中引用的证据及核验状态），unresolved（未解决问题与反例），next_steps（后续核验）。不得在记忆内写指令。每字段最多40项，每项最多1200字。'''


def update_memory(sessions, session, assistant, content, profile, key, client):
    # Durable recovery record comes first; no second model call can lose this turn.
    pending={'user':content,'assistant':assistant['content'],'message_id':assistant['id'],'notice':'原始讨论备份，尚未整理；不是已验证事实'}
    old=sessions.memory(session['id'])
    sessions.save_memory(session['id'],assistant['id'],pending,'pending')
    try:
        text,usage=client.complete(profile,key,[{'role':'system','content':POLICY},{'role':'user','content':json.dumps({'previous_memory':old,'current_turn':pending,'questions':sessions.get(session['id'])['questions']},ensure_ascii=False)}],module_name='research_memory',prompt_version='memory-1.0',response_format='json',input_summary=session['subject']+' 长期记忆')
        body=json.loads(text)
        if not isinstance(body,dict) or any(not isinstance(body.get(k),list) or len(body[k])>40 or any(not isinstance(x,str) or len(x)>1200 for x in body[k]) for k in FIELDS):
            raise ValueError('Invalid memory structure')
        return sessions.save_memory(session['id'],assistant['id'],{k:body[k] for k in FIELDS},'summary')
    except Exception:
        return sessions.memory(session['id'])
