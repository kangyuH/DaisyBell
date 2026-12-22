"""只读核对调查范围与三段人审记录。原件、身份、顺序及权限仍须另行核实。"""

import argparse
import json
from pathlib import Path


def field(item, key):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少有效的 {key}")
    return value


def matches(receipt, decision, version, scope):
    return (
        isinstance(receipt, dict)
        and receipt.get("decision") == decision
        and receipt.get("version") == version
        and receipt.get("scope") == scope
        and isinstance(receipt.get("ref"), str)
        and bool(receipt["ref"].strip())
    )


STAGES = ("keywords", "tree", "wiki")
PREPARE_PLAN = "PREPARE plan 只摸底信息源入口，提出调查范围，等用户确认"


def check_plan(state, scope, ai):
    if "plan" not in state:
        if any(stage in state for stage in STAGES):
            return "RECHECK plan 旧稿不代表已确认范围，先核对用户原话，暂不调查"
        return PREPARE_PLAN
    plan = state["plan"]
    if not isinstance(plan, dict) or plan.get("base", []) != []:
        raise ValueError("须核实范围提议")
    version = field(plan, "version")
    proposal = field(plan, "draft")
    if plan.get("open"):
        return "RESOLVE plan 范围有未决项，请用户明确范围，暂不调查"
    human = plan.get("human")
    if not matches(human, "CONFIRMED", version, scope) or human.get("by") != "user":
        return "WAIT_USER plan 缺用户对本版调查范围的明确确认，暂不调查"

    if human["ref"].strip() == proposal.strip():
        return "RECHECK plan 请分别定位提议和用户的确认，暂不调查"

    # 范围确认须先于内容审阅，不能借用后续的回执。
    receipts = [ai]
    for name in STAGES:
        item = state.get(name)
        if isinstance(item, dict) and isinstance(item.get("human"), dict):
            receipts.append(item["human"])
    if any(str(r.get("ref", "")).strip() == human["ref"].strip() for r in receipts):
        return "RECHECK plan 范围确认与审阅共用回执，先核对原话，暂不调查"
    return None


def check(state):
    if not isinstance(state, dict):
        raise ValueError("须提供一个范围的记录")
    if not state:
        return PREPARE_PLAN
    scope = field(state, "scope")
    wiki = state.get("wiki", {})
    if not isinstance(wiki, dict) or not isinstance(wiki.get("ai", {}), dict):
        raise ValueError("请核实 Wiki 与独立审阅记录")
    ai = wiki.get("ai", {})
    if ai:
        used = ai.get("round")
        if type(used) is not int or not 1 <= used <= 3:
            raise ValueError("须核实独立审阅轮数")
        status = field(ai, "decision")
        cycle = ai.get("cycle", 1)
        if type(cycle) is not int or cycle < 1:
            raise ValueError("须核实当前审阅周期")
        if cycle > 1:
            feedback = field(ai, "feedback_ref").strip()
            after = field(ai, "after").strip()
            if feedback == after or feedback == str(ai.get("ref", "")).strip():
                raise ValueError("人工反馈与审阅回执须分别定位")
            if ai.get("disagreements") is None:
                raise ValueError("新周期缺少分歧计数")
        # Older ledgers used round to count submissions, even after agreement.
        disputes = ai.get("disagreements")
        if disputes is not None and (type(disputes) is not int or not 0 <= disputes <= 3):
            raise ValueError("须核实当前周期的分歧次数")
        if status == "STOP" or disputes == 3 or (disputes is None and used == 3 and status == "REVISE"):
            return "STOP wiki 当前周期停止。仅在用户反馈要求修改后，按原记录开启新周期"
        if disputes is not None and status in ("READY", "WAIT") and used != disputes + 1:
            raise ValueError("轮次和分歧计数不符，请核对独立审阅原记录")
        if disputes is not None and status == "REVISE" and used != disputes:
            raise ValueError("轮次和分歧计数不符，请核对独立审阅原记录")

    blocked = check_plan(state, scope, ai)
    if blocked:
        return blocked

    base = [state["plan"]["version"]]
    sources = {str(ai.get("ref", "")).strip()}
    for index, name in enumerate(STAGES):
        if name not in state:
            if any(later in state for later in STAGES[index + 1:]):
                return f"RECHECK {name} 下游稿已存在，先找回缺失的上游记录"
            if name == "keywords":
                return "PREPARE keywords 核实范围确认原话后，限该范围只读调研"
            return f"PREPARE {name} 未见本段记录，先核对是否已有原稿"
        item = state[name]
        if not isinstance(item, dict):
            raise ValueError(f"请核实 {name} 记录")
        version = field(item, "version")
        field(item, "draft")
        if version in base or item.get("base", []) != base:
            return f"RECHECK {name} 版本或上游依赖不一致"
        if item.get("open"):
            return f"RESOLVE {name} 处理未决反馈，变更后换版复核"
        if name == "wiki" and not matches(ai, "READY", version, scope):
            return "CHECK_AI wiki 先核实原轮次和本版独立审阅，暂不交稿"
        human = item.get("human")
        if not matches(human, "CONFIRMED", version, scope):
            return f"WAIT_HUMAN {name} 缺本版完整范围的人工确认"
        source = human["ref"].strip()
        if name == "wiki" and source == str(ai.get("feedback_ref", "")).strip():
            return "WAIT_HUMAN wiki 要求修订的消息不能确认修订后的版本"
        if source in sources:
            return f"WAIT_HUMAN {name} 与其他审阅共用回执，请分别核实本段人工确认"
        sources.add(source)
        base.append(version)
    return "CONTENT_ONLY 范围确认与三段记录齐全，须核原件。发布和导入权限另查"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.record.read_text(encoding="utf-8-sig"))
        print(check(data))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"记录不可用，请核实原件。{exc}\n")


if __name__ == "__main__":
    main()
