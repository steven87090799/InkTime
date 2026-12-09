"""Render the live Pages index from the curated snapshot and the main Git graph."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
import re
import subprocess

from inktime.app.domain.analysis.traditional_chinese import to_taiwan_traditional


SNAPSHOT = "3033503acc7b9c8ff48968aff3c4700466377a0f"
SOURCE = "https://github.com/steven87090799/InkTime"
TEMPLATE = Path("docs/reference/COMMIT_ROADMAP_ZH_TW.html")
TAIPEI = timezone(timedelta(hours=8))
UNRELEASED = "unreleased"
VERSION = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?\Z")
HAN = re.compile(r"[\u3400-\u9fff]")
CARD = re.compile(r'<article class="commit" id="commit-([0-9a-f]{40})"[^>]*>.*?</article>', re.S)
NOTES = re.compile(r'<section class="release[^"]*" id="version-([^"]+)"[^>]*>.*?<p class="release-note">(.*?)</p>', re.S)
CONVENTIONAL = re.compile(r"^(feat|fix|docs|test|refactor|perf|build|ci|chore|style|revert)(?:\([^)]+\))?!?:\s*", re.I)
DEPENDENCY = re.compile(r"\bbump ([\w./@-]+) from ([\w.+-]+) to ([\w.+-]+)", re.I)
PR_NUMBER = re.compile(r"(?:Merge pull request #(\d+)|\(#(\d+)\))")
ACTIONS = {
    "feat": "新增功能", "fix": "修正", "docs": "更新文件", "test": "補強測試",
    "refactor": "整理程式", "perf": "改善效能", "build": "調整建置", "ci": "更新流程",
    "chore": "維護", "style": "整理格式", "revert": "回復變更",
}
VERBS = {
    "add": "新增", "allow": "支援", "enable": "啟用", "prevent": "防止",
    "fix": "修正", "remove": "移除", "restore": "恢復", "update": "更新",
    "refactor": "整理", "improve": "改善", "test": "驗證", "bump": "更新套件",
}
AREAS = {
    "docs/reference/COMMIT_ROADMAP_ZH_TW.html": "開發路線圖",
    ".github/workflows/": "GitHub Actions 工作流程",
    "requirements-e2e.txt": "瀏覽器測試套件",
    "requirements": "Python 相依套件",
    "README": "專案說明",
    "docs/": "專案文件",
    "esp32/": "相框韌體",
    "inktime/app/domain/analysis/": "照片分析規則",
    "inktime/app/domain/rendering/": "畫面渲染",
    "inktime/app/services/analysis": "照片分析服務",
    "inktime/app/services/rendering": "渲染服務",
    "inktime/app/services/": "後端服務",
    "inktime/app/web/": "網頁介面",
    "inktime/app/api/": "API",
    "inktime/app/db/": "資料庫",
    "inktime/app/repositories/": "資料存取",
    "tests/": "自動化測試",
    "scripts/": "維護工具",
    "Dockerfile": "容器映像",
    "docker-compose": "容器部署",
}
CHANGE_VERBS = {"A": "新增", "D": "移除", "M": "修改", "T": "變更類型"}


@dataclass(frozen=True)
class Commit:
    sha: str
    date: datetime
    subject: str
    body: str
    parents: tuple[str, ...]


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args]).decode("utf-8", errors="replace")  # noqa: S603, S607


def history(head: str) -> list[Commit]:
    fields = git("log", "-z", "--encoding=UTF-8", "--format=%H%x00%cI%x00%s%x00%b%x00%P", head).split("\0")
    if fields.pop() != "" or len(fields) % 5:
        raise ValueError("Git returned incomplete commit metadata")
    return [
        Commit(sha, datetime.fromisoformat(date.replace("Z", "+00:00")), subject, body, tuple(parents.split()))
        for sha, date, subject, body, parents in zip(
            fields[::5], fields[1::5], fields[2::5], fields[3::5], fields[4::5], strict=True,
        )
    ]


def affected_files(commit: Commit) -> list[tuple[str, str]]:
    suffix = "--no-renames", "--name-status", "-z"
    if commit.parents:
        output = git("diff", *suffix, commit.parents[0], commit.sha, "--")
    else:
        output = git("diff-tree", "--root", "-r", "--no-commit-id", *suffix, commit.sha, "--")
    parts = output.split("\0")
    if parts.pop() or len(parts) % 2:
        raise ValueError(f"Invalid path list for {commit.sha}")
    return list(zip(parts[::2], parts[1::2], strict=True))


def version_key(tag: str) -> tuple[int, int, int, bool, tuple[tuple[bool, int | str], ...]]:
    match = VERSION.fullmatch(tag)
    if match is None:
        raise ValueError(f"Invalid version tag {tag}")
    major, minor, patch, label = match.groups()
    order = tuple((not piece.isdigit(), int(piece) if piece.isdigit() else piece)
                  for piece in label.split(".")) if label else ()
    return int(major), int(minor), int(patch), label is None, order


def group_history(head: str, commits: list[Commit]) -> dict[str, list[Commit]]:
    tags = git("for-each-ref", f"--merged={head}", "--format=%(refname:short)", "refs/tags").splitlines()
    groups: dict[str, list[Commit]] = {}
    assigned: set[str] = set()
    for tag in sorted((name for name in tags if VERSION.fullmatch(name)), key=version_key):
        reachable = set(git("rev-list", f"refs/tags/{tag}").splitlines())
        new = reachable - assigned
        groups[tag] = [commit for commit in commits if commit.sha in new]
        assigned.update(reachable)
    groups[UNRELEASED] = [commit for commit in commits if commit.sha not in assigned]
    return {name: group for name, group in reversed(groups.items()) if group or name != UNRELEASED}


def clean_text(value: str) -> str:
    return " ".join(value.split())


def first_sentence(text: str) -> str:
    return re.split(r"[。！？]|[.!?](?=\s|$)", text, maxsplit=1)[0].rstrip("。！？.!?") + "。"


def chinese_body(body: str) -> str:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("Roadmap-Summary:", "路線圖說明：")):
            summary = re.split(r"[:：]", line, maxsplit=1)[1].strip()
            if HAN.search(summary):
                return first_sentence(to_taiwan_traditional(summary))
    for line in lines:
        if not line.startswith(("#", ">", "Signed-off-by:", "Co-authored-by:", "Reviewed-by:")) and HAN.search(line):
            return first_sentence(to_taiwan_traditional(line.lstrip("*- ").strip()))
    return ""


def areas_for(paths: Iterable[str]) -> str:
    areas: list[str] = []
    for path in paths:
        area = next((label for prefix, label in AREAS.items() if path.startswith(prefix)), "")
        if area and area not in areas:
            areas.append(area)
    return "與".join(areas[:2])


def describe_commit(commit: Commit) -> tuple[str, str]:
    subject = clean_text(commit.subject)
    prefix = CONVENTIONAL.match(subject)
    core = subject[prefix.end():] if prefix else subject
    chinese_title = to_taiwan_traditional(core) if HAN.search(core) else ""
    description = chinese_body(commit.body)
    dependency = DEPENDENCY.search(core)
    if dependency:
        name, previous, updated = dependency.groups()
        return f"將 {name} 更新至 {updated}", description or f"把 {name} 的版本由 {previous} 更新為 {updated}。"

    if chinese_title and description:
        return chinese_title, description

    changes = affected_files(commit)
    paths = [path for _, path in changes]
    areas = areas_for(paths)
    pr = PR_NUMBER.search(subject)
    pr_label = f"（PR #{pr[1] or pr[2]}）" if pr else ""
    if chinese_title:
        title = chinese_title
    elif len(commit.parents) > 1:
        title = f"整合{areas or '分支'}的變更{pr_label}" if changes else f"合併分支提交{pr_label}"
    else:
        verb = core.split(" ", 1)[0].lower()
        action = ACTIONS[prefix[1].lower()] if prefix else VERBS.get(verb, "更新")
        title = f"{action}{areas or (paths[0] if paths else '提交紀錄')}{pr_label}"

    if description:
        return title, description
    if not changes:
        text = "保留兩條開發記錄的合併關係，合併前後的檔案內容相同。" if len(commit.parents) > 1 else "記錄一筆沒有檔案變更的提交。"
        return title, text

    items = []
    for status, path in changes[:2]:
        items.append(f"{CHANGE_VERBS.get(status, '調整')} {clean_text(path)}")
    extra = f"，另有 {len(changes) - len(items)} 個檔案變更" if len(changes) > len(items) else ""
    lead = "這次合併" if len(commit.parents) > 1 else "本次提交"
    return title, f"{lead}{'、'.join(items)}{extra}。"


def date_label(value: datetime) -> str:
    return value.astimezone(TAIPEI).date().isoformat()


def render_card(commit: Commit) -> str:
    title, description = describe_commit(commit)
    sha = commit.sha
    day = date_label(commit.date)
    return (
        f'<article class="commit" id="commit-{sha}" data-original="{escape(clean_text(commit.subject))}">\n'
        f'  <div class="row-top"><h3>{escape(title)}</h3><time datetime="{day}">{day}</time></div>\n'
        f'  <p>{escape(description)}</p>\n'
        f'  <a class="hash" href="{SOURCE}/commit/{sha}" aria-label="查看原始提交 {sha}"><code>{sha}</code></a>\n'
        '</article>'
    )


def label(version: str) -> str:
    return "尚未發布" if version == UNRELEASED else version


def render_group(version: str, group: list[Commit], cards: dict[str, str], notes: dict[str, str], opened: bool) -> str:
    pending = version == UNRELEASED
    preview = "-" in version and not pending
    kind = "" if pending else f'<span class="kind">{"候選版" if preview else "正式版"}</span>'
    date = ""
    if pending:
        note = "已合入主分支，會在首次收錄這些提交的版本出現後移入該版本。"
    else:
        tag_date = git("log", "-1", "--format=%cI", f"refs/tags/{version}").strip().replace("Z", "+00:00")
        day = date_label(datetime.fromisoformat(tag_date))
        date = f'<time datetime="{day}" title="標籤所指提交的日期">{day}</time>'
        tag_link = f'<a href="{SOURCE}/tree/{version}">原始標籤</a>'
        note = notes.get(version, tag_link)
        if not group:
            note = f"此標籤沿用先前版本的提交。{tag_link}"
    entries = "\n".join(cards[commit.sha] for commit in group)
    return (
        f'<section class="release{" preview" if preview else ""}" id="version-{version}" data-release="{version}">\n'
        f'<details{" open" if opened else ""}>\n'
        f'<summary><span class="version-line"><span class="version">{label(version)}</span>{kind}{date}'
        f'</span><span class="count">{len(group)} 筆</span></summary>\n'
        f'<p class="release-note">{note}</p>\n'
        f'{entries}\n</details>\n</section>'
    )


def replace_region(source: str, region: str, content: str) -> str:
    start = f"<!-- roadmap:{region} -->"
    end = f"<!-- /roadmap:{region} -->"
    if source.count(start) != 1 or source.count(end) != 1:
        raise ValueError(f"Missing or ambiguous template region {region}")
    before, rest = source.split(start)
    _, after = rest.split(end)
    return f"{before}{start}\n{content}\n{end}{after}"


def build(head: str) -> str:
    template = TEMPLATE.read_text(encoding="utf-8")
    saved_cards = list(CARD.finditer(template))
    saved = {match[1]: match[0] for match in saved_cards}
    original = set(git("rev-list", SNAPSHOT).splitlines())
    if len(saved_cards) != len(original) or len(original) != 796 or saved.keys() != original:
        raise ValueError("The curated snapshot must contain all 796 original commits exactly once")
    commits = history(head)
    if not original.issubset(commit.sha for commit in commits):
        raise ValueError("The main history must contain the curated snapshot")
    notes = dict(NOTES.findall(template))
    groups = group_history(head, commits)
    cards = dict(saved)
    for entry in commits:
        if entry.sha not in cards:
            cards[entry.sha] = render_card(entry)

    base_url = f"{SOURCE}/commit/{head}"
    date = date_label(commits[0].date)
    version_count = len(groups) - (UNRELEASED in groups)
    summary = (
        f'<div class="meta"><span><strong>{len(commits)}</strong> 筆提交</span>'
        f'<span><strong>{version_count}</strong> 個版本</span>'
        f'<span>更新至 <a href="{base_url}"><code>{head[:7]}</code></a> ・ {date}</span></div>'
    )
    version_nav = "\n".join(
        f'<li><a data-jump="{version}" href="#version-{version}">{label(version)}'
        f'<span class="nav-count">{len(group)}</span></a></li>'
        for version, group in groups.items()
    )
    options = "\n".join(f'<option value="{version}">{label(version)}</option>' for version in groups)
    timeline = "\n".join(
        render_group(version, group, cards, notes, index == 0)
        for index, (version, group) in enumerate(groups.items())
    )
    for region, fragment in (
        ("meta", summary), ("nav", version_nav), ("options", options), ("timeline", timeline),
    ):
        template = replace_region(template, region, fragment)
    return template.replace(f"{SOURCE}/commits/{SNAPSHOT}", f"{SOURCE}/commits/{head}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    head = git("rev-parse", "HEAD").strip()
    if args.output.resolve() == TEMPLATE.resolve():
        parser.error("The live index output must be separate from the curated snapshot")
    page = build(head)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(page, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
