import asyncio
import json
import os
from unittest.mock import patch
import unittest
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from tools.scheduling_windows_tool import SERIES, WINDOWS, SchedulingWindows, av, unpack, wall_time
from zoneinfo import ZoneInfo


class MemoryDDB:
    def __init__(self):
        self.records = {}
        self.calls = []
        self.tokens = set()

    def query(self, **args):
        self.calls.append(("query", args))
        user = args["ExpressionAttributeValues"][":user"]["S"]
        return {"Items": [{k: av(v) for k, v in item.items()}
                          for (t, sub, _), item in self.records.items()
                          if t == args["TableName"] and sub == user]}

    def get_item(self, **args):
        self.calls.append(("get", args))
        k = unpack(args["Key"])
        item = self.records.get((args["TableName"], k["userId"], k["id"]))
        return {"Item": {k: av(v) for k, v in item.items()}} if item else {}

    def put_item(self, **args):
        self.calls.append(("put", args))
        i = unpack(args["Item"])
        self.records[args["TableName"], i["userId"], i["id"]] = i

    def update_item(self, **args):
        self.calls.append(("update", args))
        k = unpack(args["Key"])
        row = self.records[args["TableName"], k["userId"], k["id"]]
        for key, value in args["ExpressionAttributeNames"].items():
            if key.startswith("#n"):
                row[value] = unpack(args["ExpressionAttributeValues"])[f":{key[1:]}"]

    def delete_item(self, **args):
        self.calls.append(("delete", args))
        k = unpack(args["Key"])
        del self.records[args["TableName"], k["userId"], k["id"]]

    def transact_write_items(self, **args):
        self.calls.append(("transact", args))
        token = args["ClientRequestToken"]
        if token in self.tokens:
            return
        old, new = (args["TransactItems"][0]["Update"], args["TransactItems"][1]["Put"])
        key = unpack(old["Key"])
        previous = self.records[old["TableName"], key["userId"], key["id"]]
        revised = unpack(new["Item"])
        revised_key = (new["TableName"], revised["userId"], revised["id"])
        values = unpack(old["ExpressionAttributeValues"])
        for alias, field in old["ExpressionAttributeNames"].items():
            if alias.startswith("#f"):
                expected = f":v{alias[2:]}"
                if expected in values and previous.get(field) != values[expected]:
                    raise RuntimeError("stale snapshot")
                if expected not in values and field in previous:
                    raise RuntimeError("stale snapshot")
        if revised_key in self.records:
            raise RuntimeError("already exists")
        previous["stopDate"] = values[":effective"]
        self.records[revised_key] = revised
        self.tokens.add(token)


class SchedulingTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryDDB()
        self.tool = SchedulingWindows(self.store, "authenticated-A", "America/Los_Angeles")

    def call(self, action, **kwargs):
        return self.tool.execute(json.dumps(dict(action=action, **kwargs)))

    def create(self, **changes):
        fields = dict(kind="work", start_date="2030-04-15", start_time="09:00", end_time="13:30")
        return self.call("create", **(fields | changes))

    def test_one_off_and_tenant_scope(self):
        create = self.create()
        self.assertTrue(create["windows_changed"])
        row = create["window"]
        self.assertTrue(row["start"].endswith("09:00-07:00"))
        tenant = "authenticated-B"
        other = SchedulingWindows(self.store, tenant, "America/Los_Angeles")
        foreign = other.execute(json.dumps(dict(action="create", kind="work", start_date="2030-04-15",
                                                start_time="11:00", end_time="12:00")))["window"]
        listed = self.call("list", from_date="2030-04-15", to_date="2030-04-15")["windows"]
        self.assertEqual([item["id"] for item in listed], [row["id"]])
        self.assertNotIn("windows_changed", self.call("edit", id=foreign["id"], start_time="08:00"))
        self.assertNotIn("windows_changed", self.call("create", userId=tenant))
        updated = self.call("edit", id=row["id"], kind="personal", start_time="08:00")
        self.assertTrue(updated["windows_changed"])
        self.assertEqual(updated["window"]["kind"], "personal")
        action = next(args for name, args in self.store.calls if name == "update")
        self.assertEqual(action["Key"]["userId"]["S"], "authenticated-A")
        self.assertIn("attribute_exists(#record_id)", action["ConditionExpression"])
        self.assertEqual({args["TableName"] for _, args in self.store.calls}, {WINDOWS, SERIES})

    def test_remove_requires_real_final_user_confirmation(self):
        row = self.create()["window"]
        self.assertTrue(self.call("remove", id=row["id"])["confirmation_required"])
        self.assertNotIn("windows_changed", self.call("confirm"))
        self.tool.observe_user("yes")
        self.assertNotIn("windows_changed", self.call("confirm"))
        self.assertTrue(self.call("remove", id=row["id"])["confirmation_required"])
        self.tool.observe_user("Confirm scheduling window.")
        self.assertTrue(self.call("confirm")["windows_changed"])
        self.assertNotIn("windows_changed", self.call("confirm"))
        self.assertEqual(len(self.store.records), 0)

    def test_weekly_edit_preserves_anchor_overrides_past_and_exclusive_boundary(self):
        row = self.create(repeat="weekly", weekdays=["Mon", "Wed"])["window"]
        self.assertEqual(row["frequency"], "1W")
        self.assertEqual(row["length_minutes"], 270)
        key = SERIES, "authenticated-A", row["id"]
        original = self.store.records[key]
        original["exceptionDates"] = ["2030-04-15", "2030-04-22", "2030-04-24"]
        original["stopDate"] = "2030-05-01"
        anchor = dict(id="anchor", userId="authenticated-A", habitId=row["id"], type="work",
                      startDate="2030-04-15T16:00:00.000Z", endDate="2030-04-15T20:30:00.000Z")
        override = dict(anchor, id="override", startDate="2030-04-22T17:00:00.000Z")
        for item in (anchor, override):
            self.store.records[WINDOWS, "authenticated-A", item["id"]] = dict(item)
        self.assertNotIn("confirmation_required", self.call("edit", id=row["id"], end_time="13:00"))
        self.assertNotIn("confirmation_required", self.call("edit", id=row["id"], end_time="13:00", scope="occurrence"))
        self.assertNotIn("confirmation_required", self.call("remove", id=row["id"]))
        proposal = self.call("edit", id=row["id"], end_time="13:00", scope="future_series",
                             effective_date="2030-04-22")
        self.assertTrue(proposal["confirmation_required"])
        self.assertTrue(proposal["effective_date_stays_excluded"])
        self.assertEqual(proposal["effective_date"], "2030-04-22")
        self.assertEqual(proposal["first_updated_occurrence"], "2030-04-29")
        self.assertEqual(proposal["proposed"]["end_time"], "13:00")
        self.assertNotIn("windows_changed", self.call("confirm"))
        self.tool.observe_user("confirm scheduling window")
        result = self.call("confirm")
        self.assertEqual(result["window"]["length_minutes"], 240)
        self.assertNotIn("windows_changed", self.call("confirm"))
        revised = self.store.records[SERIES, "authenticated-A", result["window"]["id"]]
        self.assertEqual(revised["prevVersionHabitId"], original["id"])
        self.assertEqual(revised["exceptionDates"], original["exceptionDates"])
        self.assertEqual(revised["stopDate"], "2030-05-01")
        for item in (anchor, override):
            self.assertEqual(self.store.records[WINDOWS, "authenticated-A", item["id"]], item)
        def generated(config, day_text):
            d = date.fromisoformat(day_text)
            return (config["creationDate"] <= day_text < config["stopDate"]
                    and d.strftime("%a") in config["days"] and day_text not in config["exceptionDates"])
        for day_text, expected in (("2030-04-15", (False, False)), ("2030-04-17", (True, False)),
                                   ("2030-04-22", (False, False)), ("2030-04-24", (False, False)),
                                   ("2030-04-29", (False, True)), ("2030-05-01", (False, False))):
            self.assertEqual(tuple(generated(c, day_text) for c in (original, revised)), expected)
        self.assertEqual(original["stopDate"], revised["creationDate"])
        req = next(args for name, args in self.store.calls if name == "transact")
        self.assertEqual(req["ClientRequestToken"], revised["id"])
        self.assertTrue(all(item[next(iter(item))]["TableName"] == SERIES for item in req["TransactItems"]))
        self.store.transact_write_items(**req)
        self.assertEqual(len(self.store.records), 4)

    def test_daily_split_and_conflicting_change(self):
        row = self.create(repeat="daily")["window"]
        series = self.store.records[SERIES, "authenticated-A", row["id"]]
        series["exceptionDates"] = ["2030-04-15"]
        changes = dict(id=row["id"], start_time="10:00", scope="future_series", effective_date="2030-04-16")
        self.assertTrue(self.call("edit", **changes)["confirmation_required"])
        series["exceptionDates"].append("2030-04-18")
        self.tool.observe_user("confirm scheduling window")
        self.assertNotIn("windows_changed", self.call("confirm"))
        self.assertEqual(len(self.store.records), 1)
        self.assertIsNone(series["stopDate"])
        self.assertTrue(self.call("edit", **changes)["confirmation_required"])
        self.tool.observe_user("confirm scheduling window")
        revised = self.call("confirm")["window"]
        self.assertEqual(revised["frequency"], "1D")
        self.assertEqual(revised["start_time"], "10:00")
        self.assertEqual(series["stopDate"], revised["start_date"])
        self.assertEqual(len(self.store.records), 2)

    def test_local_manager_injection_dispatch_and_asr_trust_boundary(self):
        from s2s_session_manager import S2sSessionManager, WINDOWS_TOOL
        with patch.dict(os.environ, {"CLARITY_LOCAL_SCHEDULING_WINDOWS": "0"}):
            disabled = S2sSessionManager("us-east-1", "synthetic", "authenticated-A", "UTC")
            prompt = {}
            disabled.configure_local_window_tools(prompt)
            self.assertEqual(prompt, {})
        with patch.dict(os.environ, {"CLARITY_LOCAL_SCHEDULING_WINDOWS": "1"}):
            with patch("s2s_session_manager.ddb_client", self.store):
                manager = S2sSessionManager("us-east-1", "synthetic", "authenticated-A", "UTC")
        prompt = {"toolConfiguration": {"tools": [{"toolSpec": {"name": "existing"}}]}}
        manager.configure_local_window_tools(prompt)
        manager.configure_local_window_tools(prompt)
        self.assertEqual([tool["toolSpec"]["name"] for tool in prompt["toolConfiguration"]["tools"]],
                         ["existing", WINDOWS_TOOL])
        row = self.create()["window"]
        dispatch = lambda action, **args: asyncio.run(manager.processToolUse(
            WINDOWS_TOOL, {"content": json.dumps(dict(action=action, **args))}))
        self.assertTrue(dispatch("remove", id=row["id"])["confirmation_required"])
        for role, stage in (("ASSISTANT", "FINAL"), ("USER", "SPECULATIVE"), ("USER", "FINAL")):
            manager.content_generation_stage_by_id["c"] = stage
            manager.observe_window_transcript("contentStart", {"contentId": "c", "role": role})
            manager.observe_window_transcript("textOutput", {"contentId": "c", "content": "Confirm scheduling window."})
            manager.observe_window_transcript("contentEnd", {"contentId": "c"})
            result = dispatch("confirm")
            self.assertEqual(result["tool_name"], WINDOWS_TOOL)
            self.assertEqual(bool(result.get("windows_changed")), role == "USER" and stage == "FINAL")

    def test_validation_invalid_dst_time_type_and_dates(self):
        for d, t in [(date(2027, 3, 14), "02:30"), (date(2027, 11, 7), "01:30")]:
            with self.assertRaisesRegex(ValueError, "daylight saving"):
                wall_time(d, t, ZoneInfo("America/Los_Angeles"))
        for changes in (dict(end_time="08:00"), dict(start_date="2030-04-31"),
                        dict(repeat="weekly", weekdays=["Wed"]), dict(kind="project")):
            self.assertNotIn("windows_changed", self.create(**changes))
        self.assertEqual(self.store.calls, [])


if __name__ == "__main__":
    unittest.main()
