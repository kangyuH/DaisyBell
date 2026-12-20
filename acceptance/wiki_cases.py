"""Fictional, unlabelled messages. Only the current batch reaches the model."""

from datetime import datetime, timedelta, timezone


def publication(library, pages):
    documents = []
    for node_id, title, aliases, text in pages:
        node = dict(id=node_id, title=title, revision=1, aliases=aliases,
                    parent=None if not documents else pages[0][0], refs=[])
        documents.append(dict(version=1, page=node, body=text))
    return dict(library=library, version=1, published=1, pages=documents)


def atlas(period="上月"):
    return publication("folio", [
        ("handbook", "图册工作室", [],
         "每期的图册、清单和签收记录由编辑部统一保管。发行质量以准时签收和漏交率衡量，"
         "漏交率是到期未交页数占应交页数的比例。交接资料由收件人确认版本和可用性。"),
        ("calendar", "发行日历与签收", ["例行交付"],
         "经销方在每月例会上核对图册。清单按图册封面所载的年月编制，封面年月由发行方确认，"
         "校样送达、开会和签字日期单独记录。更正后的文件仍沿用原封面的日期。"
         f"本期例行交付的是{period}图册，按图册月份归属。整批签收需要图册和明细清单匹配、"
         "校色合格、质检无阻断问题，发行方签字。连续供货按各期是否如期签收、异常是否及时闭环考核。"),
        ("pages", "页序与完整性", ["缺页", "页码"],
         "目录页码与交付包逐页核对。缺页补回后，复核清单需显示页序连续、无缺漏。"
         "自动检查工具在保留的样本上测漏检率和误报率，每次发版重复检验。"),
        ("ocr", "文字识别", ["OCR", "识别"],
         "文字识别用于提取图中文字。服务质量按识别准确率、可用性和异常恢复情况衡量。"
         "失败的影响依具体受损成果判定。重试成功率按恢复请求数占重试请求数的比例计算。"
         "通知送达以接收方回执为据。"),
        ("list", "清单和字段释义", ["取值规则"],
         "发行清单列明页序、版本、装订与交接人。取值手册以编辑部发布的最新修订为准。"
         "差异表须列出不一致的字段及两边的值。"),
    ])


def weekly():
    return publication("press", [
        ("magazine", "城市周刊", [],
         "周刊按封面期号出版，每期样刊单独验收。编辑以印刷前确认的样刊为基准，逐项确认勘误单。"),
        ("proof", "校对", ["校样"],
         "样刊的校对结果包含问题清单与核对结论。通用校对规则以修订稿在不同期号留样的漏校率衡量。"),
    ])


def steps(*rows):
    """Each row is one original batch. A trigger need not be a mention."""
    start = datetime(2026, 6, 3, 10, 0, tzinfo=timezone(timedelta(hours=8)))
    for index, row in enumerate(rows, 1):
        text, sender, people, reply = (row, "丙", "乙", None) if isinstance(row, str) else row
        message = dict(identity="inbox", chat_id="studio", topic_id="thread",
                       message_id=f"m{index}", text=text, sender=sender,
                       platform_ts=str(int((start + timedelta(minutes=index)).timestamp() * 1000)),
                       mentions=list(people), reply_to=reply)
        yield dict(messages=[message], members=[message["message_id"]])


def scenarios():
    handoff = ("甲，请核对清单。乙，请把最新规则发给甲。", "丙", "甲乙", None)
    cases = {}

    def add(key, *messages, book=None, user="乙"):
        cases[key] = dict(wiki=book or atlas(), represented_user=dict(id=user, name=user),
                          batches=list(steps(*messages)))

    # Independent capability check with a different vocabulary.
    add("check", ("唐，请负责交付展厅导览包，按馆内标准验收。今天另请你交付其中可独立验收的语音稿，注明馆内规定的格式。", "任", "唐", None),
        user="唐", book=publication("gallery", [
            ("visit", "参观资料", [],
             "馆内参观导览包包括路线图、无障碍导览和语音稿。各展厅负责人审核路线图与展品位置是否相符，"
             "并由馆长在整套资料齐备时签收。语音录制前由解说员单独签收语音稿。语音稿规定为 UTF-8 编码的 VTT 格式。"),
        ]))
    add("S01", ("甲，请核对清单。遇到困难可以找乙。", "丙", "甲乙", None))
    add("S02a", handoff, ("规则已发给甲", "乙", "", "m1"))
    add("S02b", handoff, user="甲")
    add("S03", ("甲，卡住可以问乙", "丙", "甲乙", None),
        ("乙，我卡在第三列了，请把取值规则发我", "甲", "乙", "m1"))
    add("S04", "以后每期由你负责整体交付", "请负责五月整批交付，今天先补齐图册缺页",
        ("缺页已补一半", "乙", "", "m2"))
    add("S05", "补齐五月图册缺页，再把以后每期的缺页检查自动化",
        ("本期已补齐，自动检查还在调试", "乙", "", "m1"))
    add("S06", "请降低识别失败导致的漏交风险，按漏交率验收",
        "其中超时要自动重试，单独验收重试成功率", "自动重试的最后一步是次数耗尽时告警，单独验收到达率")
    add("S07", "识别超时了，加个自动重试", "失败最好也告警", "这两项都是为了降低识别失败导致的漏交风险")
    for suffix, period in (("a", "上月"), ("b", "当月")):
        add("S08" + suffix, "请补齐本期例行交付的图册缺页", book=atlas(period))
    add("S09", "前面那批已经做了一半", "请今天核对六月清单差异，发我结果")
    add("S10", "核对第 12 期样刊并改进以后各期的校对规则",
        "第 13 期也请核对，第 12 期已核完", book=weekly())
    return cases
