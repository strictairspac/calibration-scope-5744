from app import deltas, feedback, inventory, journal, observability, policies, replay, release_checks, releases
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import digest, integer, object_value
import platform
from app.mutations import operate
from app.search import live_search


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def replay(self, actor, payload, key=None):
        """Replay an inline ``{"queries": [...]}`` batch into the ledger.

        ``queries`` may be a list/tuple (bounded) or any streaming iterable
        (e.g. a generator reading a file) so 50k inquiries never accumulate.
        A bare list/iterable or a path string is accepted as a convenience.
        """
        actor.require("search")
        if isinstance(payload, (str, bytes)):
            path = payload.decode() if isinstance(payload, bytes) else payload
            return self.replay_file(actor, path, key=key)
        if isinstance(payload, (list, tuple)) or (
                not isinstance(payload, dict) and hasattr(payload, "__iter__")):
            payload = {"queries": payload, "source": "inline"}
        payload = object_value(payload, "replay payload")
        queries = payload.get("queries")
        if queries is None:
            path = payload.get("input") or payload.get("path") or payload.get("file")
            if path is not None:
                return self.replay_file(actor, path, key=key)
            raise BusinessError("Replay payload must contain queries or an input path")
        if isinstance(queries, (list, tuple)):
            if not 1 <= len(queries) <= replay.MAX_INLINE_QUERIES:
                raise BusinessError(f"Supply between 1 and {replay.MAX_INLINE_QUERIES} inquiries")
            for query in queries:
                if type(query) is not dict:
                    raise BusinessError("Every replay entry must be an inquiry object")
            content_identity = digest(["replay", payload.get("source", "inline"), queries])
        elif isinstance(queries, (str, bytes, dict)) or not hasattr(queries, "__iter__"):
            raise BusinessError("queries must be a list of inquiries or an iterable stream")
        else:
            content_identity = None
        return replay.run_replay(self.store, actor.name, queries,
                                 source=payload.get("source", "inline"), key=key,
                                 content_identity=content_identity)

    def replay_file(self, actor, path, key=None):
        """Stream a replay file (JSON array / queries object / JSON Lines)."""
        actor.require("search")
        if not isinstance(path, str) or not path.strip() or len(path) > 4096:
            raise BusinessError("Replay input path is invalid")
        return replay.run_replay_file(self.store, actor.name, path.strip(), key=key)

    def replay_ledger(self, actor, generation=None, after=0, limit=50, inquiry_key=None):
        actor.require("search")
        return replay.list_records(self.store, generation=generation, after=after,
                                   limit=limit, inquiry_key=inquiry_key)

    def replay_verify(self, actor, record_id):
        actor.require("search")
        return replay.verify_record(self.store, record_id)

    def replay_generation(self, actor, generation):
        actor.require("search")
        return replay.generation_summary(self.store, integer(generation, "generation", 1))

    # Compatibility aliases for callers using the feature/module vocabulary.
    def replay_inquiries(self, actor, payload, key=None):
        return self.replay(actor, payload, key=key)

    def run_replay(self, actor, payload, key=None):
        return self.replay(actor, payload, key=key)

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
