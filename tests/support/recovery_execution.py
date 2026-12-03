from ai_desktop_agent.actions.primitives import Action, ActionType
from ai_desktop_agent.agent.llm.mock import MockLLMProvider
from ai_desktop_agent.agent.state import Goal, Subtask
from ai_desktop_agent.server.session import TaskSession
from ai_desktop_agent.vm.fake import FakeDisplayBackend


def recovering(plan, **kwargs):
    llm = MockLLMProvider(recover_result=plan)
    session = TaskSession(llm=llm, display=FakeDisplayBackend(), decision=None, **kwargs)
    session.loop.start(Goal(description="文書を保存する"))
    session.loop.understanding_done()
    session.loop.plan_ready([Subtask(id="s1", description="文書を保存する")])
    session.loop.record_action(Action(ActionType.LEFT_CLICK, {"x": 1, "y": 1}), False, "古い失敗")
    session.loop.action_executed()
    session.loop.wait_complete()
    session.loop.verify_failed()
    return session
