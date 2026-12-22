"""Project and library authorization, shared by the UI and the two Wiki MCP roles."""

import json
from pathlib import Path

from . import wiki
from .store import fail

AGENTS = {"wiki_editor": {"read", "edit"}, "wiki_reviewer": {"review"}}
HUMAN = {"read", "edit", "approve", "publish", "adopt", "export"}


def tools_for(role):
    from daisy_wiki.protocol import tools

    return tools(role)


class Workspaces:
    def __init__(self, core, tokens):
        self.core, self.tokens = core, tokens
        self.stores = {}
        self._validate()
        for project, config in core.projects.items():
            if "wiki_workspace" not in config:
                continue
            from daisy_wiki.store import Store

            spec = config["wiki_workspace"]
            root = Path(spec["directory"])
            if not root.is_absolute() or root.is_symlink():
                raise ValueError("Use a dedicated absolute Wiki directory")
            if spec.get("dispatch") is True and project not in core.represented_users:
                raise ValueError("Wiki dispatch requires a represented user")
            with core.connection() as db:
                if wiki.selection(db, project)["version"] and not (root / "editor.sqlite").is_file():
                    raise ValueError("Restore the project Wiki before opening this workspace")
            store = Store(root, project, spec["library"], spec.get("title", spec["library"]))
            self._check_restore(project, store)
            self.stores[project] = store
        # Persist the access boundary only once the whole configuration opens.
        # Removing a project switch must never restore legacy implicit read access.
        if self.stores:
            with core.connection(True) as db:
                for project, store in self.stores.items():
                    db.execute("INSERT OR IGNORE INTO wiki_workspaces VALUES(?,?)", (project, store.library))
                    if (
                        db.execute(
                            "SELECT library FROM wiki_workspaces WHERE project=?", (project,)
                        ).fetchone()[0]
                        != store.library
                    ):
                        raise ValueError("Wiki workspace binding changed during startup")

    def _check_restore(self, project, store):
        from daisy_wiki.release import verify_index
        from daisy_wiki.store import Identity

        with self.core.connection() as db, store.session(Identity("restore", "reader")) as session:
            adoptions = db.execute(
                """SELECT DISTINCT a.library,a.version,a.snapshot,r.sha256
                FROM wiki_adoptions a LEFT JOIN wiki_releases r USING(project,library,version)
                WHERE a.project=?""",
                (project,),
            )
            for library, version, snapshot, sha in adoptions:
                row = session.sql("SELECT * FROM releases WHERE lib=? AND seq=?", version).fetchone()
                if (
                    not row
                    or library != store.library
                    or row["snapshot"] != snapshot
                    or verify_index(session, row)["sha256"] != sha
                ):
                    raise ValueError("Restore the Wiki and dispatch ledger from a consistent backup")
                wiki.check_projection(db, project, library, version, sha)

    def _validate(self):
        actors = {}
        for auth in self.tokens.values():
            role, grants = auth["role"], auth.get("wiki_access", {})
            if not isinstance(grants, dict):
                raise ValueError("expected project Wiki grants")
            if role in AGENTS and (not grants or set(grants) != set(auth["projects"])):
                raise ValueError("Wiki agents need explicit library grants")
            for project, access in grants.items():
                if (
                    not isinstance(access, dict)
                    or access.keys() != {"permissions", "library"}
                    or not isinstance(access["permissions"], list)
                    or not all(isinstance(p, str) for p in access["permissions"])
                ):
                    raise ValueError("expected a library and an explicit list of permissions")
                rights, actor = set(access["permissions"]), auth.get("actor")
                if (
                    project not in auth["projects"]
                    or not isinstance(actor, str)
                    or not actor.strip()
                    or actor != actor.strip()
                    or not actor.isprintable()
                    or len(actor) > 180
                    or self.core.managed_wikis.get(project) != access["library"]
                    or "wiki_workspace" not in self.core.projects[project]
                ):
                    raise ValueError("invalid project Wiki identity or library")
                if role in AGENTS:
                    ok = rights == AGENTS[role]
                elif role == "human":
                    ok = "read" in rights and rights <= HUMAN
                else:
                    ok = role == "developer" and rights == {"read"}
                if not ok:
                    raise ValueError("invalid Wiki permissions for this role")
                roles = actors.setdefault((project, actor), set())
                roles.add(role)
                if "wiki_reviewer" in roles and len(roles) > 1:
                    raise ValueError("a reviewer must be independent")

    def grants(self, auth, project):
        spec = auth.get("wiki_access", {}).get(project, {})
        if (
            project not in self.stores
            or project not in auth["projects"]
            or spec.get("library") != self.stores[project].library
            or auth["role"] == "human"
            and "read" not in auth.get("permissions", ["read"])
        ):
            return set()
        return set(spec.get("permissions", []))

    def visible(self, auth, project, library=None):
        if project not in self.core.managed_wikis:
            return True
        return "read" in self.grants(auth, project) and (
            library is None or self.core.managed_wikis[project] == library
        )

    def historical(self, auth, project, run, node, offset):
        with self.core.connection() as db:
            release = wiki.pinned(db, project, run)
            if not self.visible(auth, project, release and release["library"]):
                fail("forbidden", "project Wiki access required", 403)
            return wiki.lookup(db, project, run, node_id=node, offset=offset)

    def project_info(self, auth, project):
        if "read" not in self.grants(auth, project):
            return {}
        return dict(wiki_workspace=self.stores[project].library)

    def project_snapshot(self, auth, project, **options):
        data = self.core.snapshot(project, **options)
        if not self.visible(auth, project):
            # The task, originating messages and human notes are project data.
            # Never reuse privileged labels, aliases or citations from their joins.
            data.pop("knowledge_pages", None)
            for task in data["tasks"]:
                task.pop("knowledge_nodes", None)
        hidden = set()
        for run in data["runs"]:
            if "wiki" in run and not self.visible(auth, project, run["wiki"]["library"]):
                hidden.add(run["id"])
                del run["wiki"]
                run.pop("knowledge_version", None)
        for receipt in data["receipts"]:
            if receipt["run_id"] in hidden:
                wiki.hide_citations(receipt)
        return data

    def developer(self, auth, name, args):
        from . import developer

        visible = self.visible(auth, args["project"], args.get("library"))
        if not visible and ("node_id" in args or "library" in args):
            fail("forbidden", "Wiki access required", 403)
        result = developer.call(self.core, name, args, auth["actor"])
        if not visible:
            for task in result.get("tasks", []):
                task.pop("knowledge_nodes", None)
            result.pop("knowledge_nodes", None)
        return result

    def _reviewers(self, project):
        return sorted(
            {
                spec["actor"]
                for spec in self.tokens.values()
                if spec["role"] == "wiki_reviewer" and "review" in self.grants(spec, project)
            }
        )

    def _info(self, project, store, who, rights):
        with self.core.connection() as db:
            active = wiki.selection(db, project, self.core.wiki_releases.get(project))
        with store.session(who) as session:
            result = dict(
                library=store.library,
                title=session.name,
                actor=who.name,
                published=session.published,
                active=active,
                permissions=sorted(rights),
                dispatch=self.core.projects[project]["wiki_workspace"].get("dispatch") is True,
            )
            if "edit" in rights:
                result["reviewers"] = self._reviewers(project)
            return result

    def _locate(self, project, store, who, run_id):
        """Only open the integrated reader for a matching text AND media snapshot."""
        with self.core.connection() as db:
            pinned = wiki.pinned(db, project, run_id)
            if not pinned or pinned["library"] != store.library:
                fail("not_found", "run has no matching library", 404)
            selected = db.execute(
                """SELECT generation,snapshot FROM run_wiki_adoptions r
                JOIN wiki_adoptions a USING(project,generation)
                WHERE project=? AND run_id=? AND a.library=? AND a.version=?""",
                (project, run_id, store.library, pinned["version"]),
            ).fetchone()
        if not selected:
            # Pre-workspace releases have only #30's text fingerprint.
            return dict(integrated=False, **pinned)
        with store.session(who) as session:
            row = session.one(
                "SELECT snapshot,manifest FROM releases WHERE lib=? AND seq=?", pinned["version"]
            )
            if (
                row["snapshot"] != selected["snapshot"]
                or json.loads(row["manifest"])["sha256"] != pinned["sha256"]
            ):
                fail("conflict", "historical Wiki fingerprint mismatch", 409)
        return dict(integrated=True, generation=selected["generation"], **pinned)

    def invoke(self, auth, project, name, args, *, web):
        rights = self.grants(auth, project)
        if not rights:
            fail("forbidden", "explicit project Wiki access required", 403)
        from daisy_wiki import protocol
        from daisy_wiki.content import Problem, check, key
        from daisy_wiki.release import published_copy
        from daisy_wiki.store import Identity, number

        store = self.stores[project]
        manager = bool(rights & {"approve", "publish"})
        role = (
            "reviewer"
            if "review" in rights
            else "editor"
            if "edit" in rights
            else "publisher"
            if manager
            else "reader"
        )
        who = Identity(auth["actor"], role, manager)
        try:
            check(args.get("library") == store.library, "知识库不匹配", 403)
            if web and name == "info" and set(args) == {"library"}:
                return self._info(project, store, who, rights)
            if web and name == "locate" and set(args) == {"library", "run_id"}:
                check(isinstance(args["run_id"], str), "请指定任务批次")
                return self._locate(project, store, who, args["run_id"])
            if web and name == "adopt" and "adopt" in rights:
                check(
                    set(args) == {"library", "version", "snapshot", "generation", "request_id"},
                    "请确认拟采用版本及项目代次",
                )
                check(
                    self.core.projects[project]["wiki_workspace"].get("dispatch") is True
                    and project in self.core.represented_users,
                    "未授权项目分发读取",
                    403,
                )
                generation, nonce = number(args["generation"]), key(args["request_id"])
                # Never hold the dispatch writer while reading Git or parsing the release.
                with store.session(who) as session:
                    data = published_copy(session, number(args["version"]), args["snapshot"])
                with self.core.connection(True) as db:
                    return wiki.adopt(
                        db, project, who.name, nonce, generation, data, args["snapshot"], self.core.clock()
                    )
            if name in ("submit", "replace"):
                check(args.get("reviewer") in self._reviewers(project), "审阅者未获该库授权", 403)
            result = protocol.invoke(store, who, rights, name, args, web=web)
            if name == "review" and "edit" in rights:
                result["reviewers"] = self._reviewers(project)
            return result
        except Problem as exc:
            fail("wiki", str(exc), exc.status)
