"""Local voice access to Clarity's existing availability-window records."""
import json
import re
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

TOOL = "manage_scheduling_windows"
WINDOWS = "Scheduling_Windows"
SERIES = "Scheduling_Windows_Repeat_Configs"
CONFIRM = "confirm scheduling window"
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WINDOW_TYPES = ("personal", "work")
PROPS = {
    "action": {"type": "string", "enum": ["list", "create", "edit", "remove", "confirm", "cancel"]},
    "kind": {"type": "string", "enum": ["personal", "work"]},
    "start_date": {"type": "string", "description": "YYYY-MM-DD in session time zone"},
    "end_date": {"type": "string", "description": "YYYY-MM-DD, optional for a one-off ending on the same day"},
    "start_time": {"type": "string", "description": "24-hour HH:MM"},
    "end_time": {"type": "string", "description": "24-hour HH:MM"},
    "from_date": {"type": "string", "description": "Inclusive local YYYY-MM-DD for list"},
    "to_date": {"type": "string", "description": "Inclusive local YYYY-MM-DD for list"},
    "id": {"type": "string", "description": "Exact window or series ID returned by list; required for edit/remove"},
    "scope": {"type": "string", "enum": ["future_series", "occurrence"],
              "description": "For a recurring edit, use future_series only when the user intends to change future recurring availability; otherwise clarify whether they mean one date or the series."},
    "effective_date": {"type": "string", "description": "Optional YYYY-MM-DD for a future series change, in the series time zone; defaults to today or the series start, whichever is later."},
    "repeat": {"type": "string", "enum": ["none", "daily", "weekly"]},
    "weekdays": {"type": "array", "items": {"enum": WEEKDAYS}, "uniqueItems": True},
}
ARGS = {
    "list": {"kind", "from_date", "to_date"},
    "create": {"kind", "start_date", "end_date", "start_time", "end_time", "repeat", "weekdays"},
    "edit": {"id", "kind", "start_date", "end_date", "start_time", "end_time", "scope", "effective_date"},
    "remove": {"id"}, "confirm": set(), "cancel": set(),
}
SPEC = {"toolSpec": {
    "name": TOOL,
    "description": (
        "Manage the user's work/personal availability for auto scheduling, not calendar events. "
        "Use list first to identify an exact ID for edit or remove. Ask about missing dates/times "
        "or ambiguous matches. A list shows stored one-off windows and series definitions, not expanded occurrences. "
        "Create one-off windows or daily/weekly series. For recurring edits, clarify one occurrence versus "
        "future recurring availability if ambiguous. A material future-series edit supports time or kind "
        "changes for daily or every-week series, preserves past dates and exceptions, and uses the series' saved time zone. "
        "Set scope=future_series and optional effective_date, not start_date/end_date. Single recurring occurrences and custom intervals must be edited in Calendar. "
        "When confirmation is required, state the proposed effective date, new local hours, and preserved exceptions, then ask the user to say 'confirm scheduling window'. "
        "Call confirm only after that spoken reply. Never infer confirmation from the initial request."
    ),
    "inputSchema": {"json": json.dumps({
        "type": "object", "properties": PROPS, "required": ["action"], "additionalProperties": False,
    })},
}}
_ser, _des = TypeSerializer(), TypeDeserializer()


def av(value):
    return _ser.serialize(value)


def unpack(item):
    return {k: _des.deserialize(v) for k, v in item.items()}


def utc_text(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Use a date in YYYY-MM-DD format.")
    result = date.fromisoformat(value)
    if not 1900 <= result.year <= 2200:
        raise ValueError("Use a date between 1900 and 2200.")
    return result


def wall_time(d, value, tz):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Use a local start and end time in HH:MM format.")
    naive = datetime.fromisoformat(f"{d}T{value}")
    valid = {aware.astimezone(timezone.utc) for fold in (0, 1)
             if (aware := naive.replace(tzinfo=tz, fold=fold)).astimezone(timezone.utc)
             .astimezone(tz).replace(tzinfo=None) == naive}
    if len(valid) != 1:
        raise ValueError("That local time is ambiguous or doesn't exist due to daylight saving. Choose another time.")
    return valid.pop()


class SchedulingWindows:
    def __init__(self, client, verified_subject, tz):
        if not verified_subject:
            raise ValueError("A verified user is required.")
        self.ddb = client
        self.subject = verified_subject
        self.tz = ZoneInfo(tz)
        self.pending = None
        self.confirmed = False

    def observe_user(self, text):
        """Only final USER transcript output from the active Bedrock session calls this."""
        if self.pending:
            said = " ".join(re.findall(r"[a-z]+", text.lower()))
            if monotonic() <= self.pending[0] and said == CONFIRM:
                self.confirmed = True
            else:
                self.pending = None
                self.confirmed = False

    def key(self, record_id):
        return {"userId": av(self.subject), "id": av(record_id)}

    def query(self, table):
        args = {"TableName": table, "KeyConditionExpression": "userId = :user",
                "ExpressionAttributeValues": {":user": av(self.subject)}, "ConsistentRead": True}
        result = []
        for _ in range(25):
            page = self.ddb.query(**args)
            result.extend(item for raw in page.get("Items", [])
                          if (item := unpack(raw)).get("userId") == self.subject)
            last = page.get("LastEvaluatedKey")
            if not last:
                return result
            args["ExclusiveStartKey"] = last
        raise ValueError("There are too many availability records to list by voice.")

    def find(self, record_id):
        if not isinstance(record_id, str) or not re.fullmatch(r"[\w.-]{1,160}", record_id):
            raise ValueError("Give the exact ID from the list. If there are several matches, ask which one.")
        matches = []
        for table in (WINDOWS, SERIES):
            raw = self.ddb.get_item(TableName=table, Key=self.key(record_id),
                                    ConsistentRead=True).get("Item")
            if raw and (item := unpack(raw)).get("userId") == self.subject:
                matches.append((table, item))
        if len(matches) != 1:
            raise ValueError("I couldn't find a unique availability window with that ID in your calendar.")
        return matches[0]

    def summarize(self, table, item):
        summary = {"id": item["id"], "kind": item.get("type")}
        if table == SERIES:
            start = item["startTime"]
            minute_of_day = int(start["hour"]) * 60 + int(start["minute"])
            end_minutes = minute_of_day + int(item["length"])
            summary.update(start_date=item["creationDate"], stop_date=item.get("stopDate"),
                           start_time=f"{int(start['hour']):02}:{int(start['minute']):02}",
                           end_time=f"{(end_minutes // 60) % 24:02}:{end_minutes % 60:02}",
                           end_day_offset=end_minutes // (24 * 60),
                           timezone=start["timezone"], length_minutes=int(item["length"]),
                           frequency=item["frequency"], weekdays=item.get("days") or [],
                           exception_count=len(item.get("exceptionDates") or []))
        else:
            summary.update(start=self.local(item["startDate"]).isoformat(timespec="minutes"),
                           end=self.local(item["endDate"]).isoformat(timespec="minutes"),
                           timezone=self.tz.key, linked_occurrence=bool(item.get("habitId")))
            if item.get("habitId"):
                summary["series_id"] = item["habitId"]
        return summary

    def local(self, value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(self.tz)

    def list(self, args):
        today = datetime.now(self.tz).date()
        first = day(args["from_date"]) if "from_date" in args else today
        last = day(args["to_date"]) if "to_date" in args else first + timedelta(days=6)
        if not 0 <= (last - first).days <= 90:
            raise ValueError("Give a date range of up to 91 days, with the earlier date first.")
        items = []
        for table in (WINDOWS, SERIES):
            for item in self.query(table):
                if args.get("kind") and args["kind"] != item.get("type"):
                    continue
                if table == SERIES:
                    include = day(item["creationDate"]) <= last and (
                        not item.get("stopDate") or day(item["stopDate"]) > first)
                else:
                    include = self.local(item["startDate"]).date() <= last and (
                        self.local(item["endDate"]) > datetime.combine(first, datetime.min.time(), self.tz))
                if include:
                    items.append(self.summarize(table, item))
        items.sort(key=lambda x: x.get("start", x.get("start_date", "")))
        return {"result": "Availability windows and relevant repeating series (not expanded occurrences).",
                "timezone": self.tz.key, "from_date": str(first), "to_date": str(last),
                "windows": items[:40], "more": len(items) > 40}

    def build(self, args, table=WINDOWS, old=None, series_reference=None):
        old = old or {}
        if old.get("habitId"):
            raise ValueError("This is a saved occurrence. Use Calendar for one date, or specify that you mean the recurring series.")
        kind = args.get("kind", old.get("type"))
        if kind not in WINDOW_TYPES:
            raise ValueError("Is this a work or personal availability window?")
        if table == SERIES and old:
            if "start_date" in args or "end_date" in args:
                raise ValueError("For an existing series, use times and kind only. Manage dates and weekdays in Calendar.")
            start_config = old["startTime"]
            tz = ZoneInfo(start_config["timezone"])
            start_date = series_reference or day(old["creationDate"])
            old_start = f"{int(start_config['hour']):02}:{int(start_config['minute']):02}"
            # Length is stored in minutes. Compute unchanged end as a wall clock
            # time, not against the original anchor's daylight-saving offset.
            old_end = datetime.combine(start_date, datetime.strptime(old_start, "%H:%M").time()) + timedelta(minutes=int(old["length"]))
            if "end_time" not in args and old_end.date() != start_date:
                raise ValueError("Give a new same-day end time, or edit this overnight series in Calendar.")
        else:
            tz = self.tz
            if not old and not args.get("start_date"):
                raise ValueError("What date should this availability window start?")
            old_start_dt = self.local(old["startDate"]) if old else None
            old_end = self.local(old["endDate"]) if old else None
            start_date = day(args["start_date"]) if "start_date" in args else old_start_dt.date()
            old_start = old_start_dt.strftime("%H:%M") if old_start_dt else None
        start_value = args.get("start_time", old_start)
        end_value = args.get("end_time", old_end.strftime("%H:%M") if old_end else None)
        if not start_value or not end_value:
            raise ValueError("What local time should the availability window start and end?")
        if "end_date" in args:
            end_date = day(args["end_date"])
        elif table == WINDOWS and old:
            end_date = start_date + (old_end.date() - self.local(old["startDate"]).date())
        else:
            end_date = start_date
        start, finish = wall_time(start_date, start_value, tz), wall_time(end_date, end_value, tz)
        minutes = int((finish - start).total_seconds() / 60)
        if not 0 < minutes <= 1440:
            raise ValueError("The end must be after the start, and a window cannot exceed 24 hours. Give the next date explicitly for overnight availability.")
        common = dict(old, id=old.get("id") or str(uuid4()), userId=self.subject,
                      type=kind, allDay=False)
        repeat = args.get("repeat", "none")
        if repeat not in ("none", "daily", "weekly") or ("weekdays" in args and repeat != "weekly"):
            raise ValueError("Choose no repeat, daily, or weekly with named weekdays.")
        if table == SERIES or repeat != "none":
            if end_date != start_date:
                raise ValueError("Repeating windows must start and end on the same local day.")
            hour, minute = map(int, start_value.split(":"))
            if repeat == "weekly":
                weekdays = args.get("weekdays")
                if (not isinstance(weekdays, list) or not weekdays or
                        any(d not in WEEKDAYS for d in weekdays) or len(set(weekdays)) != len(weekdays)):
                    raise ValueError("Which weekdays should this window repeat on?")
                if WEEKDAYS[start_date.weekday()] not in weekdays:
                    raise ValueError("The first date must fall on one of the selected weekdays.")
            else:
                weekdays = old.get("days", [])
            return SERIES, dict(common, name=f"{kind} availability window", creationDate=str(start_date),
                frequency=old.get("frequency") or ("1D" if repeat == "daily" else "1W"),
                days=weekdays, length=minutes, startTime={"hour": hour, "minute": minute, "timezone": tz.key},
                stopDate=old.get("stopDate"), exceptionDates=old.get("exceptionDates") or [])
        return WINDOWS, dict(common, description=f"{kind} availability window",
                             startDate=utc_text(start), endDate=utc_text(finish), habitId=None)

    def plan_series_edit(self, old, args):
        if args.get("scope") != "future_series":
            raise ValueError("Should this change future recurring availability or only one date? For one date, use Calendar.")
        if old.get("frequency") not in ("1D", "1W"):
            raise ValueError("Edit this custom recurrence in Calendar to keep its repeat pattern aligned.")
        if not any(key in args for key in ("kind", "start_time", "end_time")):
            raise ValueError("What new time or work/personal category should the recurring window use?")
        if "start_date" in args or "end_date" in args:
            raise ValueError("Use the effective date for a future-series change; it does not move the start or end date of individual occurrences.")
        tz = ZoneInfo(old["startTime"]["timezone"])
        created = day(old["creationDate"])
        earliest = max(datetime.now(tz).date(), created)
        effective = day(args["effective_date"]) if "effective_date" in args else earliest
        if effective < earliest:
            raise ValueError("Choose today or a future effective date that is within this series; past occurrences won't be changed.")
        if old.get("stopDate") and effective >= day(old["stopDate"]):
            raise ValueError("This series ends before the proposed date. List the availability windows around that date and choose the active series.")
        first_updated = self.first_projected_day(old, effective)
        if first_updated is None:
            raise ValueError("No eligible recurring dates remain after that effective date. Saved or excluded dates are untouched.")
        _, revised = self.build(args, SERIES, old, series_reference=first_updated)
        transferable = ("type", "startTime", "length")
        if all(old.get(k) == revised.get(k) for k in transferable):
            return None
        return dict(revised, id=str(uuid4()), creationDate=effective.isoformat(),
                    prevVersionHabitId=old["id"], exceptionDates=old.get("exceptionDates") or [])

    @staticmethod
    def first_projected_day(config, effective):
        exceptions = set(config.get("exceptionDates") or [])
        weekdays = set(config.get("days") or [])
        if config["frequency"] == "1W" and not weekdays.intersection(WEEKDAYS):
            return None
        stop = day(config["stopDate"]) if config.get("stopDate") else None
        for offset in range(7 * (len(exceptions) + 1)):
            candidate = effective + timedelta(days=offset)
            if stop and candidate >= stop:
                return None
            if str(candidate) not in exceptions and (
                config["frequency"] == "1D" or WEEKDAYS[candidate.weekday()] in weekdays
            ):
                return candidate
        return None

    def condition(self, table, old):
        fields = ("type", "startDate", "endDate", "habitId", "allDay") if table == WINDOWS else (
            "type", "startTime", "length", "creationDate", "frequency", "days", "stopDate", "exceptionDates", "prevVersionHabitId")
        names = {f"#f{i}": k for i, k in enumerate(fields)} | {"#record_id": "id"}
        values = {f":v{i}": av(old[k]) for i, k in enumerate(fields) if k in old}
        conditions = [f"#f{i} = :v{i}" if k in old else f"attribute_not_exists(#f{i})"
                      for i, k in enumerate(fields)]
        return {"ConditionExpression": "attribute_exists(#record_id) AND " + " AND ".join(conditions),
                  "ExpressionAttributeNames": names, "ExpressionAttributeValues": values}

    def split_series(self, old, new):
        # The old rule stops before the effective date; the new one starts on
        # that date. Both carry the same exclusions, and saved windows are
        # neither moved nor deleted. The transaction guards the exact snapshot
        # the user approved; concurrent series edits cannot overlap it.
        effective = day(new["creationDate"])
        if effective < datetime.now(ZoneInfo(new["startTime"]["timezone"])).date():
            raise ValueError("The effective date has passed. Choose a new effective date and confirm it.")
        condition = self.condition(SERIES, old)
        condition["ExpressionAttributeNames"]["#stop"] = "stopDate"
        condition["ExpressionAttributeValues"][":effective"] = av(new["creationDate"])
        self.ddb.transact_write_items(TransactItems=[
            {"Update": {"TableName": SERIES, "Key": self.key(old["id"]),
                        "UpdateExpression": "SET #stop = :effective", **condition}},
            {"Put": {"TableName": SERIES, "Item": {k: av(v) for k, v in new.items()},
                     "ConditionExpression": "attribute_not_exists(#record_id)",
                     "ExpressionAttributeNames": {"#record_id": "id"}}},
        ], ClientRequestToken=new["id"])
        return {"result": "Updated future availability. Past dates and saved exceptions were left unchanged.",
                "windows_changed": True, "window": self.summarize(SERIES, new),
                "effective_date": new["creationDate"],
                "first_updated_occurrence": str(self.first_projected_day(new, effective))}

    def mutate(self, action, table, old, new):
        if action == "edit_future_series":
            return self.split_series(old, new)
        if old:
            params = self.condition(table, old)
            names = params["ExpressionAttributeNames"]
            values = params["ExpressionAttributeValues"]
        else:
            params = {"ConditionExpression": "attribute_not_exists(#record_id)",
                      "ExpressionAttributeNames": {"#record_id": "id"}}
        if action == "remove":
            self.ddb.delete_item(TableName=table, Key=self.key(old["id"]), **params)
        elif old:
            # Update only the values changed by this tool; preserve unrelated attributes.
            changed = {k: v for k, v in new.items() if k not in ("id", "userId") and old.get(k) != v}
            if not changed:
                return {"result": "The availability window already has those settings."}
            params["UpdateExpression"] = "SET " + ", ".join(f"#n{i} = :n{i}" for i in range(len(changed)))
            for i, (k, v) in enumerate(changed.items()):
                names[f"#n{i}"] = k
                values[f":n{i}"] = av(v)
            self.ddb.update_item(TableName=table, Key=self.key(old["id"]), **params)
        else:
            self.ddb.put_item(TableName=table, Item={k: av(v) for k, v in new.items()}, **params)
        return {"result": {"create": "Created", "edit": "Updated", "remove": "Removed"}[action]
                + " the availability " + ("series." if table == SERIES else "window."),
                "windows_changed": True, "window": self.summarize(table, new or old)}

    def execute(self, content):
        try:
            args = json.loads(content or "{}")
            if not isinstance(args, dict):
                raise ValueError("Expected scheduling-window details.")
            action = args.pop("action", None)
            if action not in ARGS or args.keys() - ARGS[action] or any(v is None for v in args.values()):
                raise ValueError("Provide only the supported details for that availability-window action.")
            if "kind" in args and args["kind"] not in WINDOW_TYPES:
                raise ValueError("Choose work or personal availability.")
            if action == "confirm":
                request = self.pending
                if not request or monotonic() > request[0] or not self.confirmed:
                    raise ValueError("No confirmed proposal. Read the proposal and wait for the user to say 'confirm scheduling window'.")
                self.pending, self.confirmed = None, False
                return self.mutate(*request[1:])
            if action == "list":
                return self.list(args)
            self.pending, self.confirmed = None, False
            if action == "cancel":
                return {"result": "Canceled the pending availability-window change."}
            if action == "create":
                table, new = self.build(args)
                return self.mutate(action, table, None, new)
            table, old = self.find(args.get("id"))
            if old.get("habitId"):
                raise ValueError("This ID is one saved date. Use Calendar for that date, or list and select its recurring series for future dates.")
            if old.get("allDay"):
                raise ValueError("Use Calendar to edit all-day availability.")
            if action == "edit" and table == SERIES:
                new = self.plan_series_edit(old, args)
                if not new:
                    return {"result": "This availability series already has those settings."}
                self.pending = (monotonic() + 120, "edit_future_series", table, old, new)
                return {"result": "Confirm the future-series change. State the effective date and new local hours. Past dates and saved exceptions will be preserved. If the effective date is excluded, say that date remains unchanged and the new hours start at the next eligible occurrence. Ask the user to say 'confirm scheduling window'.",
                        "confirmation_required": True, "effective_date": new["creationDate"],
                        "effective_date_stays_excluded": new["creationDate"] in (new.get("exceptionDates") or []),
                        "first_updated_occurrence": str(self.first_projected_day(new, day(new["creationDate"]))),
                        "current": self.summarize(table, old), "proposed": self.summarize(table, new)}
            if "scope" in args or "effective_date" in args:
                raise ValueError("This is not a recurring series. Edit its specific date and time instead.")
            if action == "remove" and table == SERIES and old.get("exceptionDates"):
                raise ValueError("Use Calendar to remove a series that has saved or excluded dates.")
            new = self.build(args, table, old)[1] if action == "edit" else None
            if action == "remove":
                self.pending = (monotonic() + 120, action, table, old, new)
                return {"result": f"Confirm removal of this {'entire series' if table == SERIES else 'availability window'} before changing anything. Ask the user to say 'confirm scheduling window'.",
                        "confirmation_required": True, "current": self.summarize(table, old)}
            return self.mutate(action, table, old, new)
        except (TypeError, ValueError) as error:
            return {"result": str(error)}
        except Exception:
            # Do not send AWS internals or identifiers to the model. Conditional
            # writes also fail closed if the record changed since it was read.
            return {"result": "Couldn't complete that availability-window operation. Refresh the list and try again."}
