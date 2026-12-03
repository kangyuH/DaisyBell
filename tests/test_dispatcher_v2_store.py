"""Deterministic, offline checks. Uses only temporary SQLite and synthetic messages."""
import json
import tempfile
import unittest
from pathlib import Path

from tools.dispatcher_v2_store import Store, sqlite3


def msg(ori, trigger=False, *, thread="a", reply=None, **other):
    return dict(id=ori, trigger=trigger, text=ori, project="project", ts=1, sender="author",
                chat_id="chat", thread_id=thread, reply_to=reply, **other)


def init(directory, rows, start=0, **options):
    inputs = Path(directory)/"inputs"
    inputs.mkdir()
    (inputs/"messages.jsonl").write_text("".join(json.dumps(x)+"\n" for x in rows))
    (inputs/"handbook.md").write_text("Synthetic monthly deliveries and ongoing quality improvements.")
    (inputs/"sources.json").write_text("{}")
    nodes = [{"id":"root","parent_id":None,"title":"project","source":"source"},
             {"id":"month","parent_id":"root","title":"month","source":"source"},
             {"id":"process","parent_id":"root","title":"process","source":"source"}]
    (inputs/"seed.json").write_text(json.dumps({"project":"project","nodes":nodes}))
    return Store.initialize(directory,tracking_start=start,scope="tenant",**options)


def read(bound, limit=12):
    bound.project_context()
    bound.task_tree()
    ctx = bound.batch_context(limit=limit)
    result = ctx["members"][:]
    while ctx["next_cursor"]:
        ctx = bound.batch_context(ctx["next_cursor"],limit)
        result.extend(ctx["members"])
    return result


def action(key,kind,ids,**kw):
    return dict(key=key,kind=kind,source_ids=ids,body="Synthetic observation "+key,**kw)


def acted(mid,*keys):
    return {"message_id":mid,"outcome":"acted","action_keys":list(keys)}


def noop(mid):
    return {"message_id":mid,"outcome":"noop","reason":"Acknowledgement only"}


class V2StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def setup_store(self,rows,start=0):
        return init(self.temp.name,rows,start)

    def test_original_sender_type_and_time_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            message = msg("anchor", True, sender_type="app", created_at_ms=1788220800000)
            message["ts"] = 1788224400000
            store = init(tmp, [message])
            item = store.claim("anchor", "s1").batch_context()["members"][0]
            self.assertEqual(item["sender_type"], "app")
            self.assertEqual(item["sender_identity"]["id"], "author")
            self.assertEqual(item["timezone"], "Asia/Shanghai")
            self.assertEqual(item["created_at_local"], "2026-09-01T08:00:00+08:00")
            self.assertEqual(item["first_visible_at_local"], "2026-09-01T09:00:00+08:00")

    def test_m1_m5_atomic_replay_and_immutable_sources(self):
        store = self.setup_store([msg("p1"),msg("p2"),msg("p3",True),msg("p4",reply="p3"),msg("p5",True)])
        with self.assertRaisesRegex(ValueError,"earlier wake"):
            store.claim("p5","wrong")
        b1 = store.claim("p3","s1")
        self.assertEqual(["m1","m2","m3"],[m["message_id"] for m in read(b1,1)])
        self.assertEqual("unknown_or_invisible",b1.get_message_tasks("m4")["status"])
        a = [action("a","create",["m1","m3"],parent_id="month",title="impact"),
             action("b","follow",["m3"],task_id="process",expected_version=1)]
        d = [acted("m1","a"),noop("m2"),acted("m3","a","b")]
        with self.assertRaisesRegex(ValueError,"disagrees"):
            b1.apply_decision("r1",a,[*d[:2],acted("m3","a")])
        with store.transaction() as db:
            self.assertEqual(0,db.execute("SELECT count(*) FROM task_events WHERE batch_id IS NOT NULL").fetchone()[0])
        receipt = b1.apply_decision("r1",a,d)
        self.assertEqual(receipt,store.result("p3"))
        self.assertEqual(receipt,store.resume("p3","s1").apply_decision("r1",a,d))
        with self.assertRaisesRegex(ValueError,"different"):
            b1.apply_decision("r1",[],d)
        t = receipt["actions"][0]["task_id"]
        b2 = store.claim("p5","s2")
        rows = read(b2)
        self.assertEqual("m3",rows[0]["reply_to"])
        self.assertEqual("noop",b2.get_message_tasks("m2")["status"])
        self.assertEqual({t,"process"},set(b2.get_message_tasks(ori_id="p3",im_platform="feishu")["tasks"]))
        a2 = [action("c","follow",["m4","m5"],task_id=t,expected_version=1)]
        d2 = [acted("m4","c"),acted("m5","c")]
        got = b2.apply_decision("r2",a2,d2)
        self.assertEqual(got,Store(self.temp.name).result("p5"))
        self.assertEqual(got,store.claim("p5","ignored-retry").dispatch_result()["receipt"])
        with store.transaction() as db:
            for table,count in [("messages",5),("message_receipts",5),("event_messages",5),("outbox",2),("agent_sessions",2)]:
                self.assertEqual(count,db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            self.assertEqual(3,db.execute("SELECT count(*) FROM task_events WHERE kind<>'seed'").fetchone()[0])
            self.assertEqual(1,db.execute("SELECT count(*) FROM message_receipts WHERE outcome='noop'").fetchone()[0])
        for op in ("UPDATE task_events SET body='overwritten'", "DELETE FROM event_messages"):
            with self.assertRaises(sqlite3.IntegrityError),store.transaction(True) as db:
                db.execute(op)
        # An old bound read reconstructs task and event versions as of its own commit.
        self.assertEqual(1,b1.task_detail(t)["total"])
        self.assertEqual(2,b2.task_detail(t)["total"])

    def test_existing_event_cannot_acquire_another_source(self):
        store = self.setup_store([msg("first"),msg("wake",True)])
        batch = store.claim("wake","session")
        read(batch)
        receipt = batch.apply_decision("r",[action("record","follow",["m1"],task_id="month",expected_version=1)],
                                       [acted("m1","record"),noop("m2")])
        eid = receipt["actions"][0]["event_id"]
        with self.assertRaisesRegex(sqlite3.IntegrityError,"sealed"), store.transaction(True) as db:
            db.execute("INSERT INTO event_messages VALUES (?,?)",(eid,"m2"))
        self.assertEqual(batch.get_message_tasks("m2")["events"],[])

    def test_replace_cannot_change_an_event_through_any_unique_key(self):
        store = self.setup_store([msg("first",True),msg("second",True)])
        first = store.claim("first","session-1")
        read(first)
        event = action("progress","follow",["m1"],task_id="month",expected_version=1,
                       refs=[{"kind":"source","key":"attachment"}])
        original = first.apply_decision("r1",[event],[acted("m1","progress")])["actions"][0]["event_id"]
        with store.transaction(True) as db:
            # This is the default on clients that do not request recursive triggers.
            db.execute("PRAGMA recursive_triggers=OFF")
            before = dict(db.execute("SELECT * FROM task_events WHERE event_id=?", (original,)).fetchone())
            sql = ("INSERT OR REPLACE INTO task_events (" + ",".join(before) + ") VALUES (" +
                   ",".join("?" for _ in before) + ")")
            for key, overrides in [
                ("seq", {"event_id":"unused","action_key":"unused"}),
                ("event_id", {"seq":900,"action_key":"unused"}),
                ("batch_id/action_key", {"seq":900,"event_id":"unused"}),
            ]:
                alternate = {**before, "body":"changed", **overrides}
                with self.subTest(key=key), self.assertRaisesRegex(sqlite3.IntegrityError,"append-only"):
                    db.execute(sql,tuple(alternate.values()))
            self.assertEqual(before,dict(db.execute(
                "SELECT * FROM task_events WHERE event_id=?", (original,)).fetchone()))
            # A raw SQLite rowid is an additional collision path on the join tables.
            # The candidate event is still open; the old event and its links are sealed.
            tentative = {**before, "seq":900, "event_id":"open", "action_key":"unused"}
            db.execute(sql,tuple(tentative.values()))
            for table, columns in [
                ("event_messages","event_id,message_id"),
                ("event_refs","event_id,kind,key"),
            ]:
                fields = columns.split(",")
                prior = db.execute(f"SELECT rowid,{columns} FROM {table} WHERE event_id=?", (original,)).fetchone()
                with self.subTest(table=table), self.assertRaisesRegex(sqlite3.IntegrityError,"append-only"):
                    db.execute(f"INSERT OR REPLACE INTO {table}(rowid,{columns}) VALUES (" +
                               ",".join("?" for _ in prior) + ")",
                               (prior["rowid"],"open",*(prior[name] for name in fields[1:])))
            with self.assertRaisesRegex(sqlite3.IntegrityError,"sealed"):
                db.execute("INSERT OR REPLACE INTO event_relations VALUES (?,?,?,NULL)",
                           (original,"correct","e1"))
            db.rollback()

        second = store.claim("second","session-2")
        read(second)
        corrected = second.apply_decision("r2",[
            action("fix","correct",["m2"],task_id="month",expected_version=2,target_event_id=original),
            action("instead","replace",["m1","m2"],task_id="process",expected_version=1,target_event_id=original),
        ],[acted("m2","fix","instead")])
        correction_id = corrected["actions"][0]["event_id"]
        with self.assertRaisesRegex(sqlite3.IntegrityError,"append-only|sealed"), store.transaction(True) as db:
            db.execute("INSERT OR REPLACE INTO event_relations VALUES (?,?,?,NULL)",(correction_id,"correct","e1"))
        self.assertEqual("process",second.get_message_tasks("m1")["tasks"][0])
        self.assertTrue(first.get_message_tasks("m1")["events"][0]["valid"])
        self.assertFalse(second.get_message_tasks("m1")["events"][0]["valid"])
        self.assertEqual([{"event_id":original,"task_id":"month"}],store.lookup_ref("source","attachment"))

    def test_38_members_complete_read_gate_and_stale_claim(self):
        store = self.setup_store([msg(str(i),i==37) for i in range(38)])
        stale = store.claim("37","lost")
        b = store.claim("37","live")
        b.project_context()
        b.task_tree()
        page = b.batch_context(limit=1)
        d = [noop("m"+str(i)) for i in range(1,39)]
        with self.assertRaisesRegex(ValueError,"reads missing"):
            b.apply_decision("r",[],d)
        with self.assertRaisesRegex(ValueError,"stale"):
            stale.apply_decision("r",[],d)
        with self.assertRaisesRegex(ValueError,"cursor"):
            b.task_tree(cursor=page["next_cursor"])
        self.assertEqual(38,len(read(b,6)))
        out = b.apply_decision("r",[],d)
        self.assertIsNone(out["outbox_id"])
        self.assertEqual(38,len(out["dispositions"]))

    def test_scoped_dupes_and_anchor_only_and_first_enable(self):
        rows = [msg("before"),msg("a",thread="other"),msg("x",platform="other"),msg("x",scope="other"),
                msg("x",bot_id="one"),msg("x",True,bot_id="two"),msg("empty",True,thread=None),
                msg("late",thread="a")]
        store = self.setup_store(rows,1)
        b = store.claim("x","s1")
        self.assertEqual(["m5"],[m["message_id"] for m in read(b)])
        self.assertEqual("unknown_or_invisible",b.get_message_tasks(ori_id="x",im_platform="other")["status"])
        self.assertEqual("pending",b.get_message_tasks("m1")["status"])
        self.assertEqual("unknown_or_invisible",b.get_message_tasks("m8")["status"])
        b.apply_decision("r1",[],[noop("m5")])
        b = store.claim("empty","s2")
        self.assertEqual(["m7"],[m["message_id"] for m in read(b)])
        with store.transaction() as db:
            self.assertEqual(7,db.execute("SELECT count(*) FROM messages").fetchone()[0])
            self.assertEqual(2,db.execute("SELECT count(*) FROM observations WHERE message_id='m5'").fetchone()[0])

    def test_trusted_binding_uses_actual_scoped_mentions(self):
        binding = {"self_open_id":"owner", "bot_open_id":"bot", "chat_id":"chat"}
        anchored = msg("first", True, mentions=[{"id":"other","name":"Also mentioned"},
                                                {"id":"owner","name":"Recipient"}])
        with tempfile.TemporaryDirectory() as tmp:
            store = init(tmp, [anchored], binding=binding)
            observed = store.claim("first","s").batch_context()["trigger_observation"]
            self.assertEqual(observed["matched_dispatcher_accounts"],
                             [{"id":"owner","name":"Recipient","role":"self"}])
            self.assertEqual(observed["matched_account_role_meanings"], {"self":"调度器受托跟进的本人账号"})
        with tempfile.TemporaryDirectory() as tmp:
            mention_bot = {"id":binding["bot_open_id"],"name":"Assistant"}
            store = init(tmp, [dict(anchored,mentions=[mention_bot])], binding=binding)
            trigger = store.claim("first","s").batch_context()["trigger_observation"]
            self.assertEqual(trigger["matched_dispatcher_accounts"],[dict(mention_bot,role="bot")])
            self.assertEqual(trigger["matched_account_role_meanings"], {"bot":"调度器的机器人账号"})
        for bad in (dict(anchored,chat_id="another"), dict(anchored,mentions=[])):
            with self.subTest(row=bad), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    init(tmp,[bad],binding=binding)
                self.assertFalse((Path(tmp)/"dispatcher-v2.sqlite3").exists())

    def test_late_qualified_observation_preserves_completed_anchor_receipt(self):
        for with_increment in (False, True):
            with self.subTest(with_increment=with_increment), tempfile.TemporaryDirectory() as tmp:
                messages = [msg("late-anchor", bot_id="observer"), msg("first-wake", True)]
                if with_increment:
                    messages.append(msg("new-material"))
                messages.append(msg("late-anchor", True, bot_id="authorized"))
                store = init(tmp, messages)
                first = store.claim("first-wake","first")
                read(first)
                previous = first.apply_decision("first",[],[noop("m1"),noop("m2")])
                current = store.claim("late-anchor","later")
                view = current.batch_context()
                self.assertEqual(view["previous_anchor_receipt"]["outcome"], "noop")
                self.assertEqual(view["already_handled_anchor"]["message_id"], "m1")
                self.assertEqual(view["trigger_observation"]["bot"], "authorized")
                ids = [m["message_id"] for m in read(current)]
                self.assertEqual(ids, ["m3"] if with_increment else [])
                finished = current.apply_decision("later",[],[noop(mid) for mid in ids])
                self.assertEqual(previous,store.result("first-wake"))
                self.assertEqual(current.get_message_tasks("m1")["receipt"]["batch_id"],previous["batch_id"])
                self.assertIsNone(finished["outbox_id"])

    def test_tree_moves_observations_and_corrected_edges(self):
        store = self.setup_store([msg(str(i),True) for i in range(1,6)])
        b1 = store.claim("1","s1")
        read(b1)
        a = [action("x","create",["m1"],parent_id="month",title="group"),
             action("y","create",["m1"],parent_id="$x",title="case"),
             action("z","create",["m1"],parent_id="$y",title="evaluation")]
        res = b1.apply_decision("r1",a,[acted("m1","x","y","z")])
        top,child,leaf = [r["task_id"] for r in res["actions"]]
        self.assertEqual(["root","month",top,child],b1.task_detail(leaf)["task"]["ancestors"])
        old_id = res["actions"][2]["event_id"]
        b2 = store.claim("2","s2")
        read(b2)
        with self.assertRaisesRegex(ValueError,"cycle"):
            b2.apply_decision("bad",[action("loop","move",["m2"],task_id=top,expected_version=1,parent_id=leaf)],
                              [acted("m2","loop")])
        correction = action("wrong","invalidate_source",["m2"],task_id=leaf,expected_version=1,
                            target_event_id=old_id,target_message_id="m1")
        move = action("move","move",["m2"],task_id=leaf,expected_version=1,parent_id="process")
        b2.apply_decision("r2",[correction,move],[acted("m2","wrong","move")])
        self.assertEqual(["root","process"],b2.task_detail(leaf)["task"]["ancestors"])
        self.assertNotIn(leaf,b2.get_message_tasks("m1")["tasks"])
        self.assertIn(leaf,b1.get_message_tasks("m1")["tasks"])
        b3 = store.claim("3","s3")
        read(b3)
        refs = [{"kind":"repository","key":"sample"}]
        e = store.append_observation(leaf,"human checked","reviewer",refs,"op")
        self.assertEqual(e,store.append_observation(leaf,"human checked","reviewer",refs,"op"))
        self.assertEqual([e],store.lookup_ref("repository","sample"))
        with self.assertRaisesRegex(ValueError,"revision"):
            b3.apply_decision("r3",[],[noop("m3")])
        b3.fail("stale after review")
        b3 = store.claim("3","s3b")
        read(b3)
        b3.apply_decision("r3",[],[noop("m3")])
        self.assertEqual([],b3.task_detail(leaf)["events"][0]["sources"])

    def test_history_budget_covers_detail_and_context(self):
        store = self.setup_store([msg("1",True),msg("2",True)])
        b = store.claim("1","s1")
        read(b)
        b.apply_decision("r1",[action("a","follow",["m1"],task_id="month",expected_version=1)],[acted("m1","a")])
        b = store.claim("2","s2")
        read(b)
        for _ in range(48):
            detail = b.task_detail("month",limit=1)
            self.assertIn("original",detail["events"][0]["sources"][0])
        self.assertEqual(0,detail["remaining_budget"])
        self.assertNotIn("original",b.task_detail("month",limit=1)["events"][0]["sources"][0])
        with self.assertRaisesRegex(ValueError,"budget"):
            b.message_context("m1")
        self.assertTrue(b.message_context("m2")["budget_exhausted"])


if __name__=="__main__":
    unittest.main()
