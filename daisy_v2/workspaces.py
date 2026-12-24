"""Project and library authorization, shared by the UI and authorized MCP roles."""

from pathlib import Path

from . import wiki
from .store import fail

AGENTS = {"wiki_editor": {"read", "edit"}, "wiki_reviewer": {"review"}}
HUMAN = {"read", "edit", "approve", "publish", "adopt", "export"}


def tools_for(role):
    from daisy_wiki.protocol import tools

    return tools(role)


class Workspaces:
    def __init__(self, projects, tokens):
        self.tokens = tokens
        self.stores = {}
        specs = {p: cfg["wiki_workspace"] for p, cfg in projects.items() if "wiki_workspace" in cfg}
        directories = set()
        for spec in specs.values():
            if (
                not isinstance(spec, dict)
                or not {"directory", "library"} <= spec.keys() <= {"directory", "library", "title", "dispatch"}
                or not isinstance(spec["directory"], str)
                or not isinstance(spec["library"], str)
            ):
                raise ValueError("expected library, dedicated Wiki directory and optional title")
            root = Path(spec["directory"])
            if (
                not root.is_absolute()
                or root.resolve() != root
                or any(root.is_relative_to(path) or path.is_relative_to(root) for path in directories)
            ):
                raise ValueError("Use a dedicated absolute Wiki directory")
            directories.add(root)
        self._validate(specs)
        for project, spec in specs.items():
            from daisy_wiki.editions import EditionReader
            from daisy_wiki.store import Store

            store = Store(spec["directory"], project, spec["library"], spec.get("title", spec["library"]))
            EditionReader(store).pin()
            self.stores[project] = store

    def connect_dispatch(self, core):
        self.core = core
        if self.stores:
            # Persist the grant requirement even if a workspace is later disabled.
            with core.connection(True) as db:
                for project, store in self.stores.items():
                    db.execute("INSERT OR IGNORE INTO wiki_workspaces VALUES(?,?)", (project, store.library))
                    core.edition_readers[project] = self.editions(project, store.library)

    def editions(self, project, library):
        """Internal, explicitly scoped reader. Never resolve a grant from a task or a token here."""
        store = self.stores.get(project)
        if not store or library != store.library:
            fail("forbidden", "project Wiki not configured for this library", 403)
        from daisy_wiki.editions import EditionReader

        return EditionReader(store)

    def _validate(self, specs):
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
                    or project not in specs
                    or specs[project]["library"] != access["library"]
                ):
                    raise ValueError("invalid project Wiki identity or library")
                if role in AGENTS:
                    ok = rights == AGENTS[role]
                elif role == "developer":
                    # A developer can cover many projects but read only specific libraries.
                    ok = access["permissions"] == ["read"]
                elif role == "human":
                    ok = (
                        "read" in rights and rights <= HUMAN and isinstance(auth.get("permissions", []), list)
                    )
                else:
                    ok = False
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

    def developer_store(self, auth, project):
        if auth["role"] == "developer" and self.grants(auth, project) == {"read"}:
            return self.stores[project]
        return None

    def project_info(self, auth, project):
        if "read" not in self.grants(auth, project):
            return {}
        return dict(wiki_workspace=self.stores[project].library)

    def _reviewers(self, project):
        return sorted(
            {
                spec["actor"]
                for spec in self.tokens.values()
                if spec["role"] == "wiki_reviewer" and "review" in self.grants(spec, project)
            }
        )

    def _info(self, project, store, who, rights):
        from daisy_wiki.editions import selection

        with store.session(who) as session:
            result = dict(
                library=store.library,
                title=session.name,
                actor=who.name,
                published=session.published,
                active=selection(session),
                dispatch=self.core.projects[project]["wiki_workspace"].get("dispatch", False),
                permissions=sorted(rights),
            )
            if "edit" in rights:
                result["reviewers"] = self._reviewers(project)
            return result

    def invoke(self, auth, project, name, args, *, web):
        rights = self.grants(auth, project)
        if not rights:
            fail("forbidden", "explicit project Wiki access required", 403)
        from daisy_wiki import protocol
        from daisy_wiki.content import Problem, check
        from daisy_wiki.store import Identity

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
        who = Identity(auth["actor"], role, manager=manager, adopter="adopt" in rights)
        try:
            check(isinstance(args, dict) and args.get("library") == store.library, "知识库不匹配", 403)
            if web and name == "info" and set(args) == {"library"}:
                return self._info(project, store, who, rights)
            if web and name == "locate" and set(args) == {"library", "run_id"}:
                check(isinstance(args["run_id"], str), "请指定任务批次")
                with self.core.connection() as db:
                    ref = wiki.edition(db, project, args["run_id"])
                    if ref is None:
                        # A text-only import must never gain images from an unrelated adoption.
                        release = wiki.pinned(db, project, args["run_id"])
                        check(release and release["library"] == store.library, "未找到该批次的知识版本", 404)
                        return dict(integrated=False, **release)
                check(ref.library == store.library, "未找到该批次的知识版本", 404)
                self.editions(project, store.library).read(ref)
                return dict(integrated=True, version=ref.version, library=ref.library, generation=ref.generation)
            if name in ("submit", "replace"):
                check(args.get("reviewer") in self._reviewers(project), "审阅者未获该库授权", 403)
            result = protocol.invoke(store, who, rights, name, args, web=web)
            if name == "review" and "edit" in rights:
                result["reviewers"] = self._reviewers(project)
            return result
        except Problem as exc:
            fail("wiki", str(exc), exc.status)
