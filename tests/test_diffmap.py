from tanuki.diffmap import parse_diff

MODIFIED = """\
diff --git a/core/a.cpp b/core/a.cpp
index 1111111..2222222 100644
--- a/core/a.cpp
+++ b/core/a.cpp
@@ -10,4 +10,6 @@ void f()
 ctx
-old
+new1
+new2
+new3
 ctx
 ctx
@@ -40,3 +42,3 @@ void g()
 ctx
-x
+y
 ctx
"""


def test_modified_file_hunk_ranges():
    f = parse_diff(MODIFIED)["core/a.cpp"]
    assert f.status == "modified"
    assert f.hunks == [(10, 15), (42, 44)]
    assert f.hunk_index(12) == 0
    assert f.hunk_index(16) is None


def test_two_hunks_separate_indices():
    f = parse_diff(MODIFIED)["core/a.cpp"]
    assert f.hunk_index(10) == 0 and f.hunk_index(42) == 1 and f.hunk_index(44) == 1
    assert f.hunk_index(41) is None


def test_added_file():
    d = parse_diff("""\
diff --git a/new.hpp b/new.hpp
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/new.hpp
@@ -0,0 +1,3 @@
+a
+b
+c
""")
    f = d["new.hpp"]
    assert f.status == "added" and f.old_path is None and f.hunks == [(1, 3)]


def test_deleted_file_has_no_hunks():
    d = parse_diff("""\
diff --git a/old.cpp b/old.cpp
deleted file mode 100644
index 4444444..0000000
--- a/old.cpp
+++ /dev/null
@@ -1,2 +0,0 @@
-a
-b
""")
    f = d["old.cpp"]
    assert f.status == "deleted" and f.hunks == []


def test_rename_keyed_by_new_path():
    d = parse_diff("""\
diff --git a/old/x.cpp b/new/x.cpp
similarity index 90%
rename from old/x.cpp
rename to new/x.cpp
index 5555555..6666666 100644
--- a/old/x.cpp
+++ b/new/x.cpp
@@ -1,3 +1,3 @@
 a
-b
+c
 d
""")
    f = d["new/x.cpp"]
    assert f.status == "renamed" and f.old_path == "old/x.cpp" and f.hunks == [(1, 3)]
    assert "old/x.cpp" not in d


def test_pure_rename_without_hunks():
    d = parse_diff("""\
diff --git a/p.cpp b/q.cpp
similarity index 100%
rename from p.cpp
rename to q.cpp
""")
    assert d["q.cpp"].status == "renamed" and d["q.cpp"].hunks == []


def test_binary_file():
    d = parse_diff("""\
diff --git a/img.png b/img.png
index 7777777..8888888 100644
Binary files a/img.png and b/img.png differ
""")
    f = d["img.png"]
    assert f.status == "binary" and f.hunks == []


def test_hunk_without_count_means_one_line():
    d = parse_diff("""\
diff --git a/s.txt b/s.txt
--- a/s.txt
+++ b/s.txt
@@ -3 +3 @@
-a
+b
""")
    assert d["s.txt"].hunks == [(3, 3)]


def test_pure_deletion_hunk_omitted():
    d = parse_diff("""\
diff --git a/s.txt b/s.txt
--- a/s.txt
+++ b/s.txt
@@ -5,2 +4,0 @@
-a
-b
""")
    assert d["s.txt"].hunks == []


def test_several_files_and_lines_that_look_like_headers():
    d = parse_diff("""\
diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1,1 +1,1 @@
---- not a header
+++++ not a header either
diff --git a/b.txt b/b.txt
--- a/b.txt
+++ b/b.txt
@@ -7,1 +7,1 @@
-x
+y
""")
    assert d["a.txt"].hunks == [(1, 1)] and d["b.txt"].hunks == [(7, 7)]


def test_miscounted_hunk_does_not_swallow_next_file():
    d = parse_diff("""\
diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1,5 +1,5 @@
-x
+y
diff --git a/b.txt b/b.txt
--- a/b.txt
+++ b/b.txt
@@ -2,1 +2,1 @@
-x
+y
""")
    assert d["a.txt"].hunks == [(1, 5)] and d["b.txt"].hunks == [(2, 2)]
