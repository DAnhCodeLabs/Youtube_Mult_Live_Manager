"""Schedules from Excel: strange files, what cells mean, the effect on the table, the preview window, the workbook we write."""
from __future__ import annotations

import io
import os
import random
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from PySide2.QtCore import QMimeData, QPoint, Qt, QUrl
from PySide2.QtGui import QDropEvent, QFontMetrics

from streamnexa_ui import batch as batch_module
from streamnexa_ui import schedule_book, schedule_file, workbook
from streamnexa_ui.batch import new_row
from streamnexa_ui.import_dialog import ImportDialog
from streamnexa_ui.schedule_book import example_rows, write_schedule
from streamnexa_ui.schedule_file import build_plan, candidates, read_duration, read_start, understand
from streamnexa_ui.workbook import Cell, Sheet, WorkbookError, is_date_format, read
from tests.test_batch_ui import BatchPageTests
from tests.test_qt_ui import APP, ROOT

NOW = datetime(2026, 12, 25, 12, 0)
ICON = ROOT / "build/assets/livesolis.ico"
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
RELATED = "http://schemas.openxmlformats.org/package/2006/relationships"


def package(sheet: str, *, strings: str = "", styles: str = "", book: str = "", links: str = "", main: str = MAIN, office: str = OFFICE) -> bytes:
    """A small workbook written by hand, as other programs write them."""
    parts = {
        "_rels/.rels": f'<Relationships xmlns="{RELATED}"><Relationship Id="r" Type="{office}/officeDocument" Target="/xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{main}" xmlns:r="{office}">{book}<sheets><sheet name="Sheet1" sheetId="1" r:id="a"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{RELATED}"><Relationship Id="a" Type="{office}/worksheet" Target="worksheets/s.xml"/>'
                                      f'<Relationship Id="b" Type="{office}/sharedStrings" Target="t.xml"/><Relationship Id="c" Type="{office}/styles" Target="st.xml"/></Relationships>',
        "xl/worksheets/s.xml": f'<worksheet xmlns="{main}" xmlns:r="{office}">{sheet}</worksheet>',
        "xl/t.xml": f'<sst xmlns="{main}">{strings}</sst>', "xl/st.xml": f'<styleSheet xmlns="{main}">{styles}</styleSheet>'}
    if links:
        parts["xl/worksheets/_rels/s.xml.rels"] = f'<Relationships xmlns="{RELATED}">{links}</Relationships>'
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return output.getvalue()


def sheet_of(*rows: list[object], name: str = "Lịch phát") -> Sheet:
    cells = {number: {column: value if isinstance(value, Cell) else Cell(value) for column, value in enumerate(row) if value not in ("", None)}
             for number, row in enumerate(rows, start=1)}
    return Sheet(name, {number: row for number, row in cells.items() if row})


class FileCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="streamnexa-excel-")
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def file(self, data: bytes, name: str = "a.xlsx") -> Path:
        path = self.root / name
        path.write_bytes(data)
        return path


class ReaderTests(FileCase):
    def test_every_way_a_program_stores_a_cell(self) -> None:
        sheet = ('<sheetData><row r="2"><c r="B2" t="s"><v>0</v></c><c r="C2" t="s"><v>1</v></c><c r="D2" t="inlineStr"><is><t>trong ô</t></is></c>'
                 '<c r="E2" t="str"><f>A1&amp;B1</f><v>từ công thức</v></c><c r="F2" t="b"><v>1</v></c><c r="G2" t="e"><v>#N/A</v></c>'
                 '<c r="H2" s="1"><v>46381.5</v></c><c r="I2" s="2"><v>1.5</v></c><c r="J2"><v>12.5</v></c><c r="K2" s="1"/>'
                 '<c r="L2" t="str"><f>HYPERLINK("https://drive.google.com/x","Xem")</f><v>Xem</v></c></row>'
                 '<row><c><v>7</v></c><c><v>8</v></c></row></sheetData><hyperlinks><hyperlink ref="B2" r:id="k"/></hyperlinks>')
        strings = '<si><t>Chuỗi _x0041_</t></si><si><r><t>đậm </t></r><r><t>thường</t></r><rPh sb="0" eb="1"><t>BỎ</t></rPh></si>'
        styles = '<numFmts><numFmt numFmtId="170" formatCode="[h]:mm:ss;@"/></numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="170"/></cellXfs>'
        links = f'<Relationship Id="k" Type="{OFFICE}/hyperlink" Target="https://drive.google.com/y" TargetMode="External"/>'
        for main, office in ((MAIN, OFFICE), ("http://purl.oclc.org/ooxml/spreadsheetml/main", "http://purl.oclc.org/ooxml/officeDocument/relationships")):
            found = read(self.file(package(sheet, strings=strings, styles=styles, links=links, main=main, office=office)))[0].rows
            row = found[2]
            self.assertEqual([row[column].value for column in range(1, 10)],
                             ["Chuỗi A", "đậm thường", "trong ô", "từ công thức", True, "#N/A", 46381.5, 1.5, 12.5])
            self.assertEqual([row[column].kind for column in range(4, 10)], ["text", "bool", "error", "date", "date", "number"])
            self.assertEqual((row[1].link, row[11].link), ("https://drive.google.com/y", "https://drive.google.com/x"))
            self.assertNotIn(10, row)
            self.assertEqual([cell.value for cell in found[3].values()], [7.0, 8.0])  # cells and rows without an address

    def test_date_formats_are_told_from_numbers(self) -> None:
        for code in ("dd/mm/yyyy", "h:mm", "[h]:mm:ss", "[mm]:ss", '[$-42A]dddd", "d mmmm', "yyyy\\-mm", "[Red]hh:mm;@"):
            self.assertTrue(is_date_format(code), code)
        for code in ("General", "0.00", "#,##0 \"đồng\"", "0%", "@", "[Red]0.0", "0.00E+00", '"Ngày "0', "\\d0"):
            self.assertFalse(is_date_format(code), code)

    def test_files_that_count_from_1904_shift_dates_but_not_lengths(self) -> None:
        styles = '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="46"/></cellXfs>'
        cells = lambda text, column, row: f'<c r="{column}{row}" t="inlineStr"><is><t>{text}</t></is></c>'  # noqa: E731
        sheet = ("<sheetData><row r=\"1\">" + "".join(cells(text, column, 1) for column, text in zip("ABCDE", ("Tên live", "Video", "Thời lượng", "Ngày phát", "Giờ phát")))
                 + "</row><row r=\"2\">" + cells("A", "A", 2) + cells("https://drive.google.com/1", "B", 2)
                 + '<c r="C2" s="2"><v>1.5</v></c><c r="D2" s="1"><v>44919</v></c><c r="E2" s="2"><v>0.75</v></c></row></sheetData>')
        schedule = understand(read(self.file(package(sheet, styles=styles, book='<workbookPr date1904="1"/>')))[0], [], NOW)
        self.assertEqual((schedule.lines[0].values["duration"], schedule.lines[0].values["startAt"]), ("36:00:00.000", "25-12-2026 18:00:00"))

    def test_wrong_files_end_in_a_message_that_says_what_to_do(self) -> None:
        good = package("<sheetData/>")
        hostile = "<!DOCTYPE x [<!ENTITY a 'aaaaaaaaaa'><!ENTITY b '&a;&a;&a;'>]>"
        bomb = io.BytesIO(good)
        with zipfile.ZipFile(bomb, "a") as archive, self.assertWarns(UserWarning):
            archive.writestr("xl/worksheets/s.xml", hostile + f'<worksheet xmlns="{MAIN}"/>')
        for data, name, words in ((b"", "a.xlsx", "rỗng"), (b"\xd0\xcf\x11\xe0" + bytes(600), "a.xls", "mật khẩu"), (b"%PDF-1.7", "a.xlsx", "không phải file Excel"),
                                  (good[:len(good) // 2], "a.xlsx", "hỏng"), (bomb.getvalue(), "a.xlsx", "không an toàn"), (b"a\x00b", "a.csv", "không phải file CSV")):
            with self.assertRaises(WorkbookError) as raised:
                read(self.file(data, name))
            self.assertIn(words, str(raised.exception), name)
        with self.assertRaisesRegex(WorkbookError, "Không đọc được"):
            read(self.root / "missing.xlsx")
        with patch.object(workbook, "MAX_FILE_BYTES", 10), self.assertRaisesRegex(WorkbookError, "quá lớn"):
            read(self.file(good))

    def test_a_small_file_that_unpacks_to_a_huge_one_is_refused(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in zipfile.ZipFile(io.BytesIO(package("<sheetData/>"))).namelist():
                text = zipfile.ZipFile(io.BytesIO(package("<sheetData/>"))).read(name)
                archive.writestr(name, text + (b" " * 70_000_000 if name.endswith("s.xml") else b""))
        self.assertLess(len(output.getvalue()), 200_000)
        started = time.monotonic()
        with self.assertRaisesRegex(WorkbookError, "quá nhiều dữ liệu"):
            read(self.file(output.getvalue()))
        self.assertLess(time.monotonic() - started, 3)

    def test_damaged_files_never_raise_anything_else(self) -> None:
        source = schedule_book.Book().save(example_rows(NOW), NOW)
        parts = {name: zipfile.ZipFile(io.BytesIO(source)).read(name) for name in zipfile.ZipFile(io.BytesIO(source)).namelist()}
        seed, turns = int(os.environ.get("EXCEL_DAMAGE_SEED", 7)), int(os.environ.get("EXCEL_DAMAGE_TURNS", 400))
        chance, refused = random.Random(seed), 0
        for turn in range(turns):
            if turn % 2:
                data = bytearray(source)
                for _ in range(chance.randint(1, 12)):
                    data[chance.randrange(len(data))] = chance.randrange(256)
            else:  # damage inside a part, which a checksum would otherwise catch first
                victim = chance.choice(sorted(parts))
                text = bytearray(parts[victim])
                start = chance.randrange(len(text))
                text[start:start + chance.randint(1, 40)] = bytes(chance.randrange(32, 127) for _ in range(chance.randint(0, 9)))
                output = io.BytesIO()
                with zipfile.ZipFile(output, "w") as archive:
                    for name, content in parts.items():
                        archive.writestr(name, bytes(text) if name == victim else content)
                data = output.getvalue()
            try:
                for sheet in candidates(read(self.file(bytes(data)))):
                    build_plan(understand(sheet, [self.root], NOW), [], new_row, NOW)
            except WorkbookError:
                refused += 1
        self.assertGreater(refused, 40)

    def test_csv_from_excel_and_google_sheets(self) -> None:
        text = 'Tên live{0}Video{0}Thời lượng\r\n"Một, hai"{0}"C:\\a.mp4\nC:\\b.mp4"{0}01:00:00\r\n'
        for encoding, delimiter in (("utf-8-sig", ","), ("utf-8", ";"), ("utf-16", "\t")):
            sheet = read(self.file(text.format(delimiter).encode(encoding), "a.csv"))[0]
            line = understand(sheet, [], NOW).lines[0]
            self.assertEqual((line.values["name"], line.values["videos"], line.number), ("Một, hai", ["C:\\a.mp4", "C:\\b.mp4"], 2), encoding)

    def test_very_long_sheets_stop_early(self) -> None:
        rows = "".join(f'<row r="{number}"><c r="A{number}"><v>1</v></c></row>' for number in range(1, 200))
        with patch.object(workbook, "MAX_ROWS", 50):
            sheet = read(self.file(package(f"<sheetData>{rows}</sheetData>")))[0]
        self.assertEqual((len(sheet.rows), sheet.truncated), (50, True))


class MeaningTests(FileCase):
    def test_lengths_of_time(self) -> None:
        for value, expected in (("03:00:00", "03:00:00.000"), ("3:0:5.5", "03:00:05.500"), ("1:30", "01:30:00.000"), ("1h30", "01:30:00.000"), ("90 phút", "01:30:00.000"),
                                ("3 giờ", "03:00:00.000"), ("2 tiếng 15 phút", "02:15:00.000"), ("45p", "00:45:00.000"), ("30 giây", "00:00:30.000"), ("3h30s", "03:00:30.000"),
                                ("45", None), ("", None), ("0:00:00", None), ("lâu", None), ("-1h", None)):
            self.assertEqual(read_duration(Cell(value)), expected, value)
        for days, expected in ((1 / 24, "01:00:00.000"), (1.5, "36:00:00.000"), (0.0208333333, "00:30:00.000"), (100 / 24 / 3600, "00:01:40.000"), (0, None), (-1, None), (500, None)):
            self.assertEqual(read_duration(Cell(float(days), "date")), expected, days)
        self.assertIsNone(read_duration(Cell(3.0, "number")))  # hours or minutes? never guessed

    def test_dates_and_times(self) -> None:
        date, clock = Cell(46381.0, "date"), Cell(20 / 24, "date")
        for cells, expected in (((date, clock, None), "25-12-2026 20:00:00"), ((Cell("25/12/2026"), Cell("20h"), None), "25-12-2026 20:00:00"),
                                ((Cell("2026-12-26"), Cell("8:30 PM"), None), "26-12-2026 20:30:00"), ((Cell("ngày mai"), Cell("12:15 sa"), None), "26-12-2026 00:15:00"),
                                ((None, clock, None), "25-12-2026 20:00:00"), ((None, Cell("9:00"), None), "26-12-2026 09:00:00"), ((Cell("2/1"), Cell("9:00"), None), "02-01-2027 09:00:00"),
                                ((Cell(46381.75, "date"), None, None), "25-12-2026 18:00:00"), ((None, None, Cell("25/12/2026 20:00:30")), "25-12-2026 20:00:30"),
                                ((None, None, Cell("2026-12-25T20:00:00")), "25-12-2026 20:00:00"), ((None, None, Cell(46381.5, "date")), "25-12-2026 12:00:00"),
                                ((None, None, None), ""), ((None, Cell("Thủ công"), None), "")):
            self.assertEqual(read_start(*cells, 0, NOW), (expected, ""), cells)
        for cells, words in (((date, None, None), "thiếu giờ"), ((Cell("32/1"), clock, None), "Ngày phát"), ((Cell("30/2/2027"), clock, None), "Ngày phát"), ((date, Cell("25:00"), None), "Giờ phát"),
                             ((date, Cell("20"), None), "Giờ phát"), ((None, None, Cell("tối nay")), "Bắt đầu"), ((None, None, Cell(46381.0, "date")), "thiếu giờ")):
            start, problem = read_start(*cells, 0, NOW)
            self.assertEqual(start, "", cells)
            self.assertIn(words, problem, cells)

    def test_columns_are_found_by_title_in_any_order(self) -> None:
        sheet = sheet_of(["BẢNG LIVE THÁNG 12"], [], ["Giờ (24h)", "VIDEO 2", "Phụ trách", "ten live", "Video 1", "Chế độ", "Stream key"],
                         [Cell(0.5, "date"), "https://drive.google.com/b", "An", "A", "https://drive.google.com/a", "lặp", "k-1"])
        schedule = understand(sheet, [], NOW)
        line = schedule.lines[0]
        self.assertEqual((line.number, line.values["key"], line.values["mode"], schedule.unknown), (4, "k-1", "repeat_duration", ["Phụ trách"]))
        self.assertEqual(line.values["videos"], ["https://drive.google.com/b", "https://drive.google.com/a"])
        self.assertEqual(line.values["startAt"], "26-12-2026 12:00:00")
        with self.assertRaisesRegex(WorkbookError, "Không tìm thấy bảng lịch"):
            candidates([sheet_of(["Họ tên", "Tuổi"], ["An", "5"])])
        example, hidden, mine = (sheet_of(["Tên live", "Video"], name=name) for name in ("Ví dụ", "Ẩn", "Tháng 12"))
        hidden.hidden = True
        self.assertEqual([item.name for item in candidates([example, hidden, mine, sheet_of(["Tên live", "Video"])])], ["Lịch phát", "Tháng 12"])

    def test_videos_from_folders_bare_names_and_links(self) -> None:
        library = self.root / "kho"
        folder = self.root / "Giáng sinh"
        for path in (library, folder):
            path.mkdir()
        for name in ("tập 10.mp4", "tập 2.mp4", "ảnh.jpg"):
            (folder / name).write_bytes(b"x")
        (library / "Lò sưởi.mp4").write_bytes(b"x")
        found = lambda *cells: schedule_file.read_videos([cell if isinstance(cell, Cell) else Cell(cell) for cell in cells], [self.root, library])  # noqa: E731
        self.assertEqual(found(str(folder))[0], [str(folder / "tập 2.mp4"), str(folder / "tập 10.mp4")])  # 2 before 10
        self.assertEqual(found("Giáng sinh")[0], found(str(folder))[0])
        self.assertEqual(found("Lò sưởi.mp4; lò sưởi")[0], [str(library / "Lò sưởi.mp4"), str(library / "lò sưởi.mp4")])
        self.assertEqual(found(Cell("Bấm xem", "text", "https://drive.google.com/z"))[0], ["https://drive.google.com/z"])
        videos, problems, notes = found("D:\\khong\\co.mp4")
        self.assertEqual((videos, problems), (["D:\\khong\\co.mp4"], []))  # it may be copied later: the table judges it again
        self.assertIn("Chưa thấy file", notes[0])
        for text in ("video hay nhất", "Q:\\khong\\co", str(library.parent / "rong")):
            (self.root / "rong").mkdir(exist_ok=True)
            self.assertEqual((found(text)[0], len(found(text)[1])), ([], 1), text)

    def test_mistakes_are_named_and_do_not_hide_each_other(self) -> None:
        head = ["Tên live", "Khóa luồng", "Video", "Cách phát", "Thời lượng", "Ngày phát", "Giờ phát", "Thứ tự phát"]
        sheet = sheet_of(head, ["A", "có dấu cách", "abc", "bay", Cell(5.0, "number"), "x", "9:00", "lung tung"], ["", "k", "", "Lặp đủ giờ"],
                         [Cell("#REF!", "error"), "", "https://drive.google.com/1", "Phát một lượt"], ["", "", "", "", "", "", ""])
        plan = build_plan(understand(sheet, [], NOW), [], new_row, NOW)
        self.assertEqual([line.number for line in plan.lines], [2, 3, 4])
        self.assertEqual(plan.good, [])
        text = [" | ".join(line.errors) for line in plan.lines]
        self.assertEqual(plan.lines[1].row["duration"], "")  # no invented length on a line that lacks one
        for words in ("Khóa luồng không hợp lệ", "Video “abc”", "Cách phát “bay”", "chưa rõ là giờ hay phút", "Ngày phát “x”", "Thứ tự phát"):
            self.assertIn(words, text[0])
        self.assertIn("Thiếu tên live | Thiếu thời lượng", text[1])
        self.assertIn("ô bị lỗi công thức #REF!", text[2])


class PlanTests(unittest.TestCase):
    HEAD = ["Tên live", "Khóa luồng", "Video", "Cách phát", "Thời lượng", "Ngày phát", "Giờ phát"]

    def plan(self, rows: list[list[object]], current: list[dict] = ()):
        return build_plan(understand(sheet_of(self.HEAD, *rows), [], NOW), list(current), new_row, NOW)

    def test_the_file_is_the_whole_table(self) -> None:
        old = [new_row(name="A", keySaved=True, keyHint="1234", videos=["C:/a.mp4"], order="shuffle", duration="02:00:00.000", startAt="26-12-2026 08:00:00"),
               new_row(name="B", keySaved=True, videos=["C:/b.mp4"]), new_row(name="D", key="typed-key"), new_row()]
        plan = self.plan([["a", "", "", "Lặp đủ giờ", "5:00:00"], ["C", "k-c", "https://drive.google.com/c", "24/7"], ["D", "new-key", "https://drive.google.com/d", "24/7"]], old)
        self.assertEqual([row["name"] for row in plan.rows], ["a", "C", "D"])  # B is gone, nothing is merged
        first = plan.rows[0]
        # Nothing of the old "A" is left except its stored key (which the engine finds by the row id).
        self.assertEqual((first["videos"], first["order"], first["duration"], first["startAt"]), ([], "sequential", "05:00:00.000", ""))
        self.assertEqual((first["uid"], first["keySaved"], first["keyHint"]), (old[0]["uid"], True, "1234"))
        self.assertEqual([line.kept_key for line in plan.lines], [True, False, False])
        self.assertEqual((plan.rows[2]["key"], plan.rows[2]["uid"] == old[2]["uid"]), ("new-key", False))  # a key in the file wins
        self.assertEqual(old[0]["duration"], "02:00:00.000")  # planning changes nothing
        missing = self.plan([["A", "", "https://drive.google.com/c", "Lặp đủ giờ", ""]], old)
        self.assertEqual(missing.lines[0].errors, ["Thiếu thời lượng"])  # an empty cell is empty, not "as before"

    def test_a_stored_key_is_given_to_one_live_only(self) -> None:
        old = [new_row(name="A", keySaved=True), new_row(name="B", keySaved=True, keyCleared=True)]
        plan = self.plan([["A", "", "https://drive.google.com/c", "24/7"]] * 2 + [["B", "", "https://drive.google.com/c", "24/7"]], old)
        self.assertEqual([line.kept_key for line in plan.lines], [True, False, False])
        self.assertEqual(len({row["uid"] for row in plan.rows}), 3)
        self.assertIn("Chưa có khóa luồng; dán sau trong bảng", plan.lines[1].warnings)

    def test_limit_duplicates_and_past_times(self) -> None:
        rows = [[f"L{number}", "k", "https://drive.google.com/c", "24/7"] for number in range(103)]
        plan = self.plan(rows, [new_row(name=f"O{number}") for number in range(50)])
        self.assertEqual((len(plan.rows), len(plan.good), plan.clean), (100, 100, False))
        self.assertIn("tối đa 100", plan.lines[-1].errors[0])
        plan = self.plan([["A", "k", "https://drive.google.com/c", "24/7", "", "24/12/2026", "9:00"], ["a", "k", "https://drive.google.com/c", "24/7"]])
        self.assertEqual([line.warnings for line in plan.lines], [["Giờ phát đã qua"], ["Trùng tên với dòng 2"]])
        self.assertEqual((plan.clean, self.plan([]).clean), (True, False))


class WorkbookTests(FileCase):
    def test_an_exported_table_comes_back_unchanged(self) -> None:
        chance = random.Random(3)
        rows = []
        for number in range(100):
            mode = chance.choice(["repeat_duration", "repeat_forever", "once"])
            videos = [f"D:\\Vidéo & <nhạc> {number}\\{part} 'x\".mp4" for part in range(chance.randint(1, 5))]
            start = NOW + timedelta(seconds=chance.randint(1, 10 ** 7))
            rows.append(new_row(name=chance.choice(["=1+1", "24/7", "007", "Lò sưởi ấm", "a&b<c>"]) + f" {number}", key=f"key-{number:04d}-abcd-efgh", videos=videos, mode=mode,
                                order=chance.choice(["sequential", "shuffle"]) if len(videos) > 1 else "sequential",
                                duration=f"{chance.randint(0, 400):02d}:{chance.randint(0, 59):02d}:{chance.randint(1, 59):02d}.{chance.choice(['000', '250'])}" if mode == "repeat_duration" else "01:00:00.000",
                                startAt=chance.choice(["", start.strftime("%d-%m-%Y %H:%M:%S")])))
        path = write_schedule(self.root, "xuat", rows, ICON, NOW)
        plan = build_plan(understand(candidates(read(path))[0], [], NOW), [], new_row, NOW)
        names = ("name", "key", "videos", "mode", "order", "duration", "startAt")
        self.assertEqual([[row[name] for name in names] for row in plan.rows], [[row[name] for name in names] for row in rows])
        self.assertEqual([line.errors for line in plan.lines], [[]] * 100)
        seconds = write_schedule(self.root, "giay", [new_row(name="A", videos=["C:\\a.mp4"], mode="once", startAt="25-12-2026 20:00:30")], ICON, NOW)
        with zipfile.ZipFile(seconds) as archive:
            self.assertIn("hh:mm:ss", archive.read("xl/styles.xml").decode().replace("[hh]:mm:ss", ""))  # shown, so a CSV copy keeps them

    def test_template_is_valid_empty_and_never_overwrites(self) -> None:
        first = write_schedule(self.root / "excel", "Mau", [], ICON, NOW)
        first.write_bytes(first.read_bytes() + b"")
        stamp = first.read_bytes()
        second = write_schedule(self.root / "excel", "Mau", [], ICON, NOW)
        self.assertEqual((first.name, second.name, first.read_bytes() == stamp), ("Mau.xlsx", "Mau (2).xlsx", True))
        self.assertEqual(sorted(path.name for path in (self.root / "excel").iterdir()), ["Mau (2).xlsx", "Mau.xlsx"])  # no temporary file left
        sheets = read(first)
        self.assertEqual([sheet.name for sheet in sheets], ["Lịch phát", "Ví dụ", "Hướng dẫn"])
        self.assertEqual(([sheet.name for sheet in candidates(sheets)], understand(candidates(sheets)[0], [], NOW).lines), (["Lịch phát"], []))
        with zipfile.ZipFile(first) as archive:
            self.assertIsNone(archive.testzip())
            self.assertTrue(archive.read("xl/media/logo.png").startswith(b"\x89PNG"))
            for name in archive.namelist():
                if name.endswith((".xml", ".rels")):
                    ElementTree.fromstring(archive.read(name))
            page = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        order = [element.tag.rpartition("}")[2] for element in page]
        self.assertEqual(sorted(set(order), key=order.index), ["sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols", "sheetData", "mergeCells", "conditionalFormatting",
                                                               "dataValidations", "pageMargins", "pageSetup", "headerFooter", "drawing"])  # Excel insists on this order
        self.assertEqual(schedule_book.logo_png(self.root / "missing.ico"), b"")
        self.assertTrue(write_schedule(self.root, "khong logo", [], self.root / "missing.ico", NOW).is_file())

    def test_example_sheet_follows_its_own_rules(self) -> None:
        sheet = next(item for item in read(write_schedule(self.root, "a", [], ICON, NOW)) if item.name == "Ví dụ")
        lines = understand(sheet, [], NOW).lines
        self.assertEqual([line.values["mode"] for line in lines], ["repeat_duration", "repeat_forever", "once", "repeat_duration"])
        self.assertEqual([[text for text in line.problems if "thư mục" not in text] for line in lines], [[], [], [], []])


class ImportWindowTests(BatchPageTests):
    """The real page with the preview window (BatchPageTests gives the fake engine)."""
    HEAD = ["Tên live", "Khóa luồng", "Video", "Cách phát", "Thời lượng"]

    def csv(self, *rows: list[str], name: str = "lich.csv") -> Path:
        path = Path(self.temporary.name) / name
        path.write_text("\n".join("\t".join(row) for row in (self.HEAD, *rows)), encoding="utf-8")
        return path

    def open(self, path: Path, chosen: str = "") -> ImportDialog:
        dialog = ImportDialog(self.window, path, self.page.library(), lambda: len(self.page.rows), self.page.plan_import, lambda: chosen)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self.wait(dialog)
        return dialog

    def wait(self, dialog: ImportDialog, words: str = "") -> None:
        until = time.monotonic() + 5
        while (dialog.plan is None and "Đang đọc" in dialog.message.text()) and time.monotonic() < until:
            APP.processEvents()
            time.sleep(0.005)
        APP.processEvents()

    def test_preview_counts_filters_and_explains(self) -> None:
        dialog = self.open(self.csv(["A", "k-1", "https://drive.google.com/a", "24/7", ""], ["B", "", "https://drive.google.com/b", "Lặp", "2h"], ["", "k", "x", "24/7", ""]))
        self.assertEqual([pill.text() for pill in (dialog.good, dialog.warned, dialog.wrong)], ["2 dòng nhập được", "1 dòng cần xem lại", "1 dòng lỗi, sẽ bỏ qua"])
        self.assertEqual((dialog.accept_button.text(), dialog.accept_button.isEnabled()), ("Nhập 2 live, bỏ 1 dòng lỗi", True))
        dialog.only_problems.setChecked(True)
        self.assertEqual([row["cells"][0] for row in dialog.table.rows_model.rows], ["3", "4"])
        dialog.table.selectRow(1)
        self.assertIn("Dòng 4: Thiếu tên live", dialog.message.text())
        self.assertEqual(self.page.rows, [])  # looking changes nothing

    def test_window_never_cuts_or_scrolls(self) -> None:
        dialog = self.open(self.csv(*(["Tên khá dài của một buổi live số " + str(number), "k", "https://drive.google.com/a", "bay", ""] for number in range(100))))
        table = dialog.table
        self.assertEqual((table.verticalScrollBar().maximum(), table.horizontalScrollBar().maximum()), (0, 0))
        font = table.horizontalHeader().font()
        font.setPixelSize(12)
        font.setBold(True)
        for column, title in enumerate(table.rows_model.headers):
            self.assertLessEqual(QFontMetrics(font).horizontalAdvance(title) + 22, table.columnWidth(column), title)
        seen = [row["cells"][0] for row in table.rows_model.rows]
        while dialog.following.isEnabled():
            dialog.turn(1)
            seen += [row["cells"][0] for row in table.rows_model.rows]
        self.assertEqual(seen, [str(number) for number in range(2, 102)])
        for widget in (dialog.open_button, dialog.again_button, dialog.other_button, dialog.accept_button):
            self.assertGreaterEqual(widget.width(), widget.sizeHint().width(), widget.text())

    def test_fixing_the_file_and_reading_again_imports_by_itself(self) -> None:
        self.fill(3)
        path = self.csv(["A", "", "https://drive.google.com/a", "bay", ""])
        dialog = self.open(path)
        self.assertFalse(dialog.accept_button.isEnabled())
        self.assertIn("thay toàn bộ 3 live", dialog.effect.text())
        path.write_bytes(b"")
        dialog.again_button.click()
        self.wait(dialog)
        self.assertEqual((dialog.accept_button.isEnabled(), dialog.table.rows_model.rows, dialog.result()), (False, [], 0))
        self.assertIn("File rỗng", dialog.message.text())
        self.csv(["A", "", "https://drive.google.com/a", "24/7", ""])
        dialog.again_button.click()
        self.wait(dialog)
        self.assertEqual((dialog.result(), dialog.isVisible()), (1, False))  # nothing left to decide

    def test_other_file_other_sheet_and_unexpected_errors(self) -> None:
        other = self.csv(["Khác", "", "https://drive.google.com/a", "bay", ""], name="khac.csv")
        dialog = self.open(self.csv(["A", "", "https://drive.google.com/a", "bay", ""]), str(other))
        self.assertTrue(dialog.sheets.isHidden())
        dialog.other_button.click()
        self.wait(dialog)
        self.assertEqual(dialog.table.rows_model.rows[0]["cells"][1], "Khác")
        two = [sheet_of(self.HEAD, [name, "", "https://drive.google.com/a", "24/7"], name=name) for name in ("Tuần 1", "Tuần 2")]
        with patch.object(workbook, "read", return_value=two):
            dialog.read()
            self.wait(dialog)
            self.assertFalse(dialog.sheets.isHidden())
            dialog.sheets.setCurrentIndex(1)
            dialog.sheets.activated.emit(1)
            self.wait(dialog)
        self.assertEqual(dialog.table.rows_model.rows[0]["cells"][1], "Tuần 2")
        with patch.object(workbook, "read", side_effect=RuntimeError("bất ngờ")):
            dialog.read()
            self.wait(dialog)
        self.assertIn("Không hiểu được file này", dialog.message.text())

    def test_closing_while_a_slow_drive_answers(self) -> None:
        def slow(_path):
            time.sleep(0.15)
            return [sheet_of(self.HEAD, ["A", "", "https://drive.google.com/a", "24/7"])]
        with patch.object(workbook, "read", side_effect=slow):
            dialog = ImportDialog(self.window, self.csv(), self.page.library(), lambda: 0, self.page.plan_import, lambda: "")
            dialog.show()
            dialog.reject()
            until = time.monotonic() + 0.4
            while time.monotonic() < until:
                APP.processEvents()
                time.sleep(0.01)
        self.assertIsNone(dialog.plan)

    def run_import(self, path: Path, accept: bool = True) -> list[ImportDialog]:
        """Import like the menu does; returns the windows that had to open."""
        opened = []

        def run(dialog: ImportDialog) -> bool:
            opened.append(dialog)
            return accept
        with patch.object(self.page, "run_dialog", side_effect=run):
            self.page.import_excel(str(path))
            self.assertFalse(self.page.excel_button.isEnabled())  # one file at a time
            until = time.monotonic() + 5
            while self.page.importing and time.monotonic() < until:
                APP.processEvents()
                time.sleep(0.005)
        self.assertFalse(self.page.importing)
        return opened

    def test_a_correct_file_becomes_the_table_at_once_every_time(self) -> None:
        self.fill(3)
        uid = self.page.rows[0]["uid"]
        path = self.csv(["L0", "", "https://drive.google.com/new", "Phát một lượt", ""], ["Mới", "key-new-1234-5678", "https://drive.google.com/a", "Lặp đủ giờ", "02:00:00"])
        self.assertEqual(self.run_import(path), [])  # no question, no window
        self.assertEqual([(row["name"], row["mode"]) for row in self.page.rows], [("L0", "once"), ("Mới", "repeat_duration")])
        self.assertEqual(self.page.message.text(), "Đã nhập 2 live từ Excel, thay cho 3 live trong bảng cũ. Giữ khóa đã lưu của 1 live cùng tên. Ctrl+Z để hoàn tác.")
        sent = self.flush()
        self.assertEqual([(row["name"], row["key"], row["uid"] == uid) for row in sent["rows"]], [("L0", "", True), ("Mới", "key-new-1234-5678", False)])
        self.assertEqual({row["key"] for row in self.page.rows}, {""})  # sealed by the engine, gone from the desktop
        self.assertFalse([name for name, _params, _callbacks in self.bridge.calls if name in {"batch-schedule", "start", "add"}])  # an import starts nothing
        # Corrected and imported again: the same lives with the new values, not twice as many.
        self.csv(["L0", "", "https://drive.google.com/new", "Phát một lượt", ""], ["Mới", "", "https://drive.google.com/a", "Lặp đủ giờ", "03:00:00"])
        self.run_import(path)
        self.assertEqual([(row["name"], row["duration"], row["keySaved"]) for row in self.page.rows], [("L0", "01:00:00.000", True), ("Mới", "03:00:00.000", True)])
        self.page.undo()
        self.page.undo()
        self.assertEqual([row["name"] for row in self.page.rows], ["L0", "L1", "L2"])

    def test_a_file_with_mistakes_asks_before_touching_the_table(self) -> None:
        self.fill(2)
        path = self.csv(["Tốt", "", "https://drive.google.com/new", "24/7", ""], ["Hỏng", "", "x", "24/7", ""])
        self.assertEqual(len(self.run_import(path, accept=False)), 1)
        self.assertEqual([row["name"] for row in self.page.rows], ["L0", "L1"])
        opened = self.run_import(path)
        self.assertEqual((opened[0].accept_button.text(), len(opened[0].table.rows_model.rows)), ("Nhập 1 live, bỏ 1 dòng lỗi", 2))  # shown without reading twice
        self.assertEqual([row["name"] for row in self.page.rows], ["Tốt"])
        self.assertIn("Bỏ dòng lỗi: 3.", self.page.message.text())
        for name, data, words in (("khong-phai.xlsx", b"abc", "không phải file Excel"), ("trong.csv", "Tên live\tVideo\n".encode(), "chưa có live nào")):
            strange = Path(self.temporary.name) / name
            strange.write_bytes(data)
            opened = self.run_import(strange, accept=False)
            self.assertIn(words, opened[0].message.text())
        self.assertEqual([row["name"] for row in self.page.rows], ["Tốt"])

    def test_import_waits_while_the_engine_schedules(self) -> None:
        self.fill(1)
        plan = self.page.plan_import(understand(sheet_of(self.HEAD, ["A", "", "https://drive.google.com/a", "24/7"]), [], NOW))
        self.flush()
        self.judge("ok", phase="scheduling")
        with patch.object(self.page, "run_dialog") as opened:
            self.page.import_excel("a.xlsx")
        opened.assert_not_called()
        self.assertFalse(self.page.importing)
        self.page.apply_import(plan)
        self.assertEqual(len(self.page.rows), 1)
        self.assertIn("đang lên lịch", self.page.message.text())

    def test_template_and_export_from_the_menu(self) -> None:
        with patch.object(self.window, "open_folder") as opened:
            self.assertFalse(self.page.export_action.isEnabled())
            self.page.template_action.trigger()
            self.page.add_rows([new_row(name="A", key="secret-key-1234-wxyz", videos=["C:\\a.mp4"], startAt="25-12-2099 20:00:00"), new_row(name="B", keySaved=True, keyHint="9876", videos=["C:\\b.mp4"], mode="once")])
            self.page.export_action.trigger()
        folder = self.window.paths.data / "excel"
        self.assertEqual({call[0][0] for call in opened.call_args_list}, {folder})
        exported = next(folder.glob("LiveSolis - Lich phat*.xlsx"))
        with zipfile.ZipFile(exported) as archive:
            content = b"".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(b"secret-key", content)
        before = [dict(row) for row in self.page.rows]
        self.assertEqual(self.run_import(exported), [])
        self.assertEqual(self.page.rows, before)  # exporting and importing back changes nothing, keys included
        with patch.object(batch_module, "write_schedule", side_effect=PermissionError("ổ đĩa chỉ đọc")):
            self.page.template_action.trigger()
        self.assertIn("Chưa lưu được file Excel", self.page.message.text())

    def test_dropping_a_file_on_the_table(self) -> None:
        for name, wanted in (("a.xlsx", 1), ("A.CSV", 1), ("phim.mp4", 0)):
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(Path(self.temporary.name) / name))])
            event = QDropEvent(QPoint(50, 50), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
            with patch.object(self.page, "import_excel") as started:
                self.page.dropEvent(event)
                APP.processEvents()
            self.assertEqual(started.call_count, wanted, name)


# Only the helpers of the parent are wanted here, its own tests run in their module.
for _name in [name for name in dir(BatchPageTests) if name.startswith("test_")]:
    setattr(ImportWindowTests, _name, None)
del BatchPageTests


if __name__ == "__main__":
    unittest.main()
