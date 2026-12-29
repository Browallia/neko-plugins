"""Import local Apple Health archives with bounded parsing and disk-backed staging."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing, contextmanager
from itertools import groupby
from pathlib import Path, PurePosixPath

from .adapters import (
    CUMULATIVE,
    InputError,
    instant,
    metric_bound,
    metric_value,
    number,
    sleep_from_segments,
    sleep_segment,
    workout,
)
from .db import check_cancelled

MAX_EXPANDED = 2 * 1024**3
MAX_ZIP_MEMBERS = 1024
IMPORT_CHUNK_SIZE = 250
XML_METRICS = {
    "StepCount": "steps",
    "ActiveEnergyBurned": "active_energy_kcal",
    "BasalEnergyBurned": "basal_energy_kcal",
    "AppleExerciseTime": "exercise_minutes",
    "RestingHeartRate": "resting_heart_rate",
    "HeartRate": "avg_heart_rate",
    "HeartRateVariabilitySDNN": "hrv_ms",
    "OxygenSaturation": "spo2_pct",
    "RespiratoryRate": "respiratory_rate",
    "BodyMass": "weight_kg",
    "BodyFatPercentage": "body_fat_pct",
}
DECLARATION = re.compile(rb"<!DOCTYPE[ \t\n\r]+HealthData[ \t\n\r]*[\[>]")


class BoundedXML:
    def __init__(self, stream, cancelled):
        self.stream = stream
        self.cancelled = cancelled
        self.digest = hashlib.sha256()
        self.size = 0
        self.tail = b""

    def read(self, size):
        while True:
            check_cancelled(self.cancelled)
            chunk = self.stream.read(size)
            self.size += len(chunk)
            if self.size > MAX_EXPANDED:
                raise InputError("XML 解压后超过体积上限")
            self.digest.update(chunk)
            content = self.tail + chunk
            if b"\0" in content or b"<!ENTITY" in content:
                raise InputError("拒绝 XML 实体声明或非 UTF-8 XML")
            # Retain lookahead so a split declaration is checked before parsing continues.
            cutoff = max(0, len(content) - 128) if chunk else len(content)
            for match in re.finditer(rb"<!DOCTYPE", content):
                if match.start() >= cutoff:
                    break
                if not DECLARATION.match(content, match.start()):
                    raise InputError("拒绝外部 XML DTD")
            self.tail = content[cutoff:] if chunk else b""
            if cutoff or not chunk:
                return content[:cutoff]


def history_path(value):
    path = Path(value)
    if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or "\\" in str(path) or "\0" in str(path):
        raise InputError("历史导入须使用无目录穿越的主机绝对路径")
    if path.suffix.lower() not in {".zip", ".xml"}:
        raise InputError("仅支持本地 .xml 或 .zip 文件")
    return path


@contextmanager
def xml_stream(path):
    path = history_path(path)
    # Resolve one component at a time relative to pinned directory handles.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as source:
        details = os.fstat(source.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_size > MAX_EXPANDED:
            raise InputError("导入文件须为普通文件且不超过体积上限")
        if path.suffix.lower() == ".xml":
            yield source
            return
        end_record = zipfile._EndRecData(source)
        if not end_record or end_record[zipfile._ECD_SIZE] > 1024 * 1024:
            raise InputError("ZIP 中央目录无效或超过上限")
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            if (
                len(members) > MAX_ZIP_MEMBERS
                or sum(m.file_size for m in members) > MAX_EXPANDED
            ):
                raise InputError("ZIP 条目数或解压体积超过上限")
            exports = []
            for member in members:
                raw = member.orig_filename
                parts = PurePosixPath(raw).parts
                if (
                    not parts
                    or "\x00" in raw
                    or "\\" in raw
                    or raw.startswith("/")
                    or ".." in parts
                    or ":" in raw
                    or stat.S_ISLNK(member.external_attr >> 16)
                    or member.flag_bits & 1
                ):
                    raise InputError("ZIP 含不安全路径、链接或加密条目")
                if not member.is_dir() and parts[-1] == "export.xml":
                    exports.append(member)
            if len(exports) != 1:
                raise InputError("ZIP 须恰好包含一份 export.xml")
            if exports[0].compress_type not in {
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            }:
                raise InputError("export.xml 须使用标准 ZIP 存储或 DEFLATE 压缩")
            with archive.open(exports[0]) as stream:
                yield stream


def add_record(stage, row, zone):
    record_type = row.get("type", "").removeprefix("HKQuantityTypeIdentifier")
    if record_type == "HKCategoryTypeIdentifierSleepAnalysis":
        stage.execute(
            "INSERT OR IGNORE INTO sleep VALUES (?,?,?)",
            sleep_segment(
                row.get("value"), row.get("startDate"), row.get("endDate"), zone
            ),
        )
    elif record_type == "HKCategoryTypeIdentifierAppleStandHour":
        status = row.get("value")
        if status not in {
            "HKCategoryValueAppleStandHourStood",
            "HKCategoryValueAppleStandHourIdle",
        }:
            raise InputError("未知站立小时状态")
        start = instant(row.get("startDate"), zone)
        # Count each local clock hour once across devices and repeated DST hours.
        stage.execute(
            "INSERT OR IGNORE INTO metrics VALUES (?,?,?,?,?)",
            (
                start.date().isoformat(),
                "stand_hours",
                start.hour,
                start.hour,
                int(status == "HKCategoryValueAppleStandHourStood"),
            ),
        )
    elif key := XML_METRICS.get(record_type):
        unit = row.get("unit")
        if key in {"spo2_pct", "body_fat_pct"} and (
            unit is None or (unit == "%" and number(row.get("value"), 0, 100) <= 1)
        ):
            unit = "fraction"
        value = metric_value(key, row.get("value"), unit, aggregate=True)
        start = instant(row.get("startDate"), zone)
        end = instant(row.get("endDate") or row.get("startDate"), zone)
        stage.execute(
            "INSERT OR IGNORE INTO metrics VALUES (?,?,?,?,?)",
            (start.date().isoformat(), key, start.timestamp(), end.timestamp(), value),
        )


def add_workout_stat(row, stat_row):
    kind = stat_row.get("type", "").removeprefix("HKQuantityTypeIdentifier")
    units = stat_row.get("unit")
    if kind.startswith("Distance") and stat_row.get("sum") is not None:
        row.setdefault("distance", {"qty": stat_row["sum"], "units": units})
    elif kind == "ActiveEnergyBurned" and stat_row.get("sum") is not None:
        row.setdefault("activeEnergy", {"qty": stat_row["sum"], "units": units})
    elif kind == "HeartRate":
        for source, target in (
            ("average", "avg_heart_rate"),
            ("maximum", "max_heart_rate"),
        ):
            if stat_row.get(source) is not None:
                row[target] = {"qty": stat_row[source], "units": units}


class HistoryBatch:
    source = "export_xml"

    def __init__(self, stage, zone):
        self.stage = stage
        self.zone = zone
        self.skipped = 0

    def metric_rows(self):
        query = self.stage.execute("""
            SELECT day,key,SUM(value),AVG(value),MIN(value),MAX(value),(
                SELECT value FROM metrics m WHERE m.day=g.day AND m.key=g.key
                ORDER BY start DESC,end DESC,value DESC LIMIT 1)
            FROM metrics g GROUP BY day,key ORDER BY day
        """)
        for day, records in groupby(query, key=lambda record: record[0]):
            row = {}
            for _, key, total, avg, minimum, maximum, latest in records:
                value = (
                    total
                    if key in CUMULATIVE
                    else latest
                    if key in {"weight_kg", "body_fat_pct"}
                    else avg
                )
                try:
                    row[key] = metric_bound(key, value)
                    if key == "avg_heart_rate":
                        row["min_heart_rate"] = metric_bound("min_heart_rate", minimum)
                        row["max_heart_rate"] = metric_bound("max_heart_rate", maximum)
                except InputError:
                    self.skipped += 1
            if row:
                yield day, row

    def workout_rows(self):
        return (
            json.loads(row[0])
            for row in self.stage.execute("SELECT payload FROM workouts")
        )

    def sleep_rows(self):
        query = self.stage.execute("SELECT stage,start,end FROM sleep ORDER BY start")
        for day, result in sleep_from_segments(query, self.zone):
            if result:
                yield day, result
            else:
                self.skipped += 1


def parse_history(source, batch, cancelled, progress):
    stack = []
    workout_row = None
    count = 0
    parser = ET.XMLParser(encoding="utf-8")
    for event, element in ET.iterparse(source, events=("start", "end"), parser=parser):
        if event == "start":
            stack.append(element)
            if len(stack) == 1 and element.tag != "HealthData":
                raise InputError("XML 根节点须为 HealthData")
            if len(stack) == 2 and element.tag == "Workout":
                workout_row = dict(element.attrib)
            if len(stack) > 32:
                raise InputError("XML 节点嵌套超过上限")
            continue
        if (
            len(stack) == 3
            and workout_row is not None
            and element.tag == "WorkoutStatistics"
        ):
            add_workout_stat(workout_row, element.attrib)
        elif len(stack) == 2:
            count += 1
            try:
                if element.tag == "Record":
                    add_record(batch.stage, element.attrib, batch.zone)
                elif workout_row is not None:
                    item = workout(workout_row, batch.zone)
                    batch.stage.execute(
                        "INSERT INTO workouts VALUES (?)", (json.dumps(item),)
                    )
            except InputError:
                batch.skipped += 1
            workout_row = None
            if count % 2000 == 0:
                check_cancelled(cancelled)
                progress(count)
        stack.pop()
        if stack:
            stack[-1].remove(element)
        element.clear()
    progress(count)


def import_history(store, path, zone, cancelled, progress):
    with tempfile.TemporaryDirectory(
        prefix="apple-health-", dir=store.directory
    ) as temp:
        with closing(sqlite3.connect(Path(temp) / "staging.db")) as stage:
            stage.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA cache_size=-4096;
                CREATE TABLE metrics (
                    day TEXT,key TEXT,start REAL,end REAL,value REAL,
                    PRIMARY KEY(day,key,start,end,value)) WITHOUT ROWID;
                CREATE TABLE sleep (
                    stage TEXT,start REAL,end REAL,
                    PRIMARY KEY(start,stage,end)) WITHOUT ROWID;
                CREATE TABLE workouts (payload TEXT);
            """)
            stage.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
            batch = HistoryBatch(stage, zone)
            with xml_stream(path) as stream:
                source = BoundedXML(stream, cancelled)
                parse_history(source, batch, cancelled, progress)
            return store.ingest(
                source.digest.hexdigest(),
                batch,
                cancelled,
                chunk_size=IMPORT_CHUNK_SIZE,
            )
