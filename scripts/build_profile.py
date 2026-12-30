#!/usr/bin/env python3
"""JBNU-CILAB 조직 프로필 README 의 멤버 활동 섹션을 생성한다.

페이지의 대부분은 profile/README.template.md 에서 수기로 관리한다. 이 스크립트가
채우는 것은 AUTO:ACTIVITY 마커 구간 하나뿐이며, 그러기 위해 홈페이지 저장소에서
두 파일만 읽는다.

  _data/members.yml   활동 연동에 동의한 멤버의 GitHub 계정
  _data/projects.yml  연구실 저장소 판별에 쓰는 프로젝트 목록

활동 수집은 실패가 허용된다. 오류가 나면 data/activity-cache.json 의 직전 결과를
재사용하므로 섹션이 빈 채로 덮어써지지 않는다. 공개 저장소에 대한 공개 기여만
집계하며, 멤버 이메일과 실명은 출력하지 않는다.

해가 바뀌면 지난해 합계는 data/activity-history.json 에 남기고, 올해 집계 아래에
연도별 표로 계속 보여준다.
자세한 설계 배경은 ../README.md 참고.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

# ── 설정 ───────────────────────────────────────────────────────────────────
SOURCE_REPO = "JBNU-CILAB/JBNU-CILAB.github.io"

MAX_ACTIVE_REPOS = 5

# 멤버별 커밋/PR 수는 의도적으로 감춘다. 조직 첫 화면에 공개 리더보드를 두면
# 멤버 사이에 비교 압박이 생긴다. True 로 바꾸면 수치가 표에 함께 표시된다.
SHOW_MEMBER_COUNTS = False

# 멤버들은 수업 과제나 개인 프로젝트 저장소에도 활발히 커밋한다. 조직 소유
# 저장소와 projects.yml 에 등록된 저장소만 집계해, 관련성 판단 기준도 같은
# 단일 진실 공급원에서 나오도록 한다.
LAB_ORG = "JBNU-CILAB"
RESTRICT_TO_LAB_REPOS = True

# 연도별 기록을 남기기 시작하는 해. 이보다 앞선 해는 소급하지 않는다.
HISTORY_SINCE = 2026

# 지난해 합계는 이듬해 2월 1일에 확정한다. 12월에 작성한 커밋이 1월에 병합되면
# GitHub 이 작성일 기준으로 지난해 기여에 소급해 넣으므로, 1월 한 달은 갱신할
# 때마다 다시 집계한다. 확정된 뒤에는 멤버 구성이 바뀌어도 고치지 않는다.
SETTLE_MONTH = 2

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "profile" / "README.template.md"
OUTPUT = ROOT / "profile" / "README.md"
CACHE = ROOT / "data" / "activity-cache.json"
HISTORY = ROOT / "data" / "activity-history.json"

API = "https://api.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
SESSION = requests.Session()
SESSION.headers.update({
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "jbnu-cilab-profile-builder",
})
if TOKEN:
    SESSION.headers["Authorization"] = f"Bearer {TOKEN}"


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def field(item: dict, key: str, default: str = "") -> str:
    return str(item.get(key) or default).strip()


def fetch_yaml(path: str):
    """홈페이지 저장소의 기본 브랜치에서 YAML 파일을 읽는다."""
    resp = SESSION.get(f"{API}/repos/{SOURCE_REPO}/contents/{path}", timeout=30)
    resp.raise_for_status()
    text = base64.b64decode(resp.json()["content"]).decode("utf-8")
    return yaml.safe_load(text) or []


# ── 멤버 활동 ──────────────────────────────────────────────────────────────
ACTIVITY_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    login
    url
    contributionsCollection(from: $from, to: $to) {
      commitContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner url isPrivate }
        contributions { totalCount }
      }
      pullRequestContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner url isPrivate }
        contributions { totalCount }
      }
    }
  }
}
"""


def graphql(query: str, variables: dict) -> dict:
    resp = SESSION.post(
        f"{API}/graphql",
        json={"query": query, "variables": variables},
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    # 삭제되거나 이름이 바뀐 계정은 NOT_FOUND 오류와 함께 user: null 로 돌아온다.
    # 이를 실패로 취급하면 계정 하나 때문에 갱신 전체가 캐시로 폴백하므로,
    # 호출한 쪽에서 해당 멤버만 건너뛰도록 그대로 넘긴다.
    fatal = [e for e in payload.get("errors") or [] if e.get("type") != "NOT_FOUND"]
    if fatal:
        raise RuntimeError(fatal[0].get("message", "GraphQL error"))
    return payload.get("data") or {}


def lab_repositories(projects: list) -> set:
    """projects.yml 에 등록된 저장소 슬러그 집합."""
    prefix = "https://github.com/"
    slugs = set()
    for project in projects:
        url = field(project, "github")
        if url.startswith(prefix):
            slugs.add(url[len(prefix):].strip("/").lower())
    return slugs


def is_lab_repository(name_with_owner: str, lab_repos: set) -> bool:
    if not RESTRICT_TO_LAB_REPOS:
        return True
    slug = name_with_owner.lower()
    return slug in lab_repos or slug.startswith(f"{LAB_ORG.lower()}/")


def opted_in_members(members: list) -> list:
    return [
        m for m in members
        if isinstance(m, dict) and m.get("github_activity") and field(m, "github")
    ]


def fetch_activity(members: list, lab_repos: set, year: int, now: datetime) -> list:
    """한 해 동안 누적된 멤버별 공개 기여를 수집한다.

    올해는 지금까지, 지난 해는 그해 12월 31일까지를 KST 기준으로 집계한다.

    비공개 기여는 두 겹으로 차단된다. 토큰이 멤버 본인의 것이 아니므로 GraphQL
    이 애초에 공개 활동만 반환하고, 비공개 저장소는 아래에서 한 번 더 걸러진다.
    연구실과 무관한 저장소도 함께 제외한다.
    """
    since = datetime(year, 1, 1, tzinfo=KST)
    until = min(now, datetime(year + 1, 1, 1, tzinfo=KST) - timedelta(seconds=1))
    window = {
        "from": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "to": until.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    rows = []
    for member in opted_in_members(members):
        login = field(member, "github")
        user = graphql(ACTIVITY_QUERY, {"login": login, **window}).get("user")
        if not user:
            log(f"  ! 존재하지 않는 GitHub 계정, 건너뜀: {login}")
            continue

        repos: dict[str, dict] = {}
        collection = user["contributionsCollection"]
        for api_field, counter in (
            ("commitContributionsByRepository", "commits"),
            ("pullRequestContributionsByRepository", "pull_requests"),
        ):
            for entry in collection[api_field]:
                repo = entry["repository"]
                if repo["isPrivate"]:
                    continue
                if not is_lab_repository(repo["nameWithOwner"], lab_repos):
                    continue
                slot = repos.setdefault(repo["nameWithOwner"], {
                    "name_with_owner": repo["nameWithOwner"],
                    "url": repo["url"],
                    "commits": 0,
                    "pull_requests": 0,
                })
                slot[counter] += entry["contributions"]["totalCount"]

        ranked = sorted(
            repos.values(),
            key=lambda r: r["commits"] + r["pull_requests"],
            reverse=True,
        )
        rows.append({
            "login": user["login"],
            "url": user["url"],
            "commits": sum(r["commits"] for r in ranked),
            "pull_requests": sum(r["pull_requests"] for r in ranked),
            "repos": ranked,
        })
        log(f"  · {year} {login}: 연구실 저장소 {len(ranked)}곳")

    return rows


def summarize(members: list) -> dict:
    """멤버별 기여를 연구실 전체 합계로 접는다. 개인을 식별할 정보는 남지 않는다."""
    return {
        "commits": sum(m["commits"] for m in members),
        "pull_requests": sum(m["pull_requests"] for m in members),
        "repositories": len({r["name_with_owner"] for m in members for r in m["repos"]}),
    }


def load_json(path: Path, label: str):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"  ! {label}을(를) 읽을 수 없음: {exc}")
        return None


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def missing_years(history: dict, now: datetime) -> list:
    """기록이 아예 없는 지난 연도."""
    return [y for y in range(HISTORY_SINCE, now.year) if str(y) not in history]


def unsettled_years(history: dict, now: datetime) -> list:
    """아직 확정되지 않아 다시 집계해야 하는 지난 연도."""
    return [
        y for y in range(HISTORY_SINCE, now.year)
        if not history.get(str(y), {}).get("final")
    ]


def render_history(history: dict, before) -> list:
    """집계 중인 해보다 앞선 연도의 합계 표. 최근 연도가 위로 온다."""
    if not isinstance(before, int):
        return []
    years = sorted((y for y in history if int(y) < before), key=int, reverse=True)
    if not years:
        return []
    lines = [
        "",
        "**Previous years**",
        "",
        "| Year | Commits | Pull requests | Repositories |",
        "| --- | ---: | ---: | ---: |",
    ]
    for y in years:
        record = history[y]
        lines.append(
            f"| {y} | {record['commits']} | {record['pull_requests']} "
            f"| {record['repositories']} |"
        )
    return lines


def render_activity(activity: dict, history: dict) -> str:
    year = activity.get("year", "")
    active = [m for m in activity.get("members", []) if m["repos"]]
    past = render_history(history, year)

    lines = [
        f"> Public contributions to lab and upstream project repositories since"
        f" January 1, {year}. Private repositories and private contributions are"
        " excluded.",
        "",
    ]

    if not active:
        lines.append("_No public contributions recorded yet this year._")
        return "\n".join(lines + past)

    if SHOW_MEMBER_COUNTS:
        lines += ["| Member | Commits | PRs | Active in |", "| --- | ---: | ---: | --- |"]
    else:
        lines += ["| Member | Active in |", "| --- | --- |"]

    for member in active:
        who = f"[@{member['login']}]({member['url']})"
        shown = member["repos"][:MAX_ACTIVE_REPOS]
        listed = ", ".join(f"[`{r['name_with_owner']}`]({r['url']})" for r in shown)
        hidden = len(member["repos"]) - len(shown)
        if hidden > 0:
            listed += f" +{hidden} more"
        if SHOW_MEMBER_COUNTS:
            lines.append(
                f"| {who} | {member['commits']} | {member['pull_requests']} | {listed} |"
            )
        else:
            lines.append(f"| {who} | {listed} |")

    total = summarize(active)
    lines += [
        "",
        f"In {year} the lab made **{total['commits']}** commits and"
        f" **{total['pull_requests']}** pull requests across"
        f" **{total['repositories']}** public repositories.",
    ]
    return "\n".join(lines + past)


# ── 템플릿 조립 ────────────────────────────────────────────────────────────
MARKER_RE = re.compile(
    r"<!-- AUTO:(?P<name>[A-Z_]+):START -->.*?<!-- AUTO:(?P=name):END -->",
    re.DOTALL,
)


def fill_markers(template: str, sections: dict) -> str:
    seen = set()

    def replace(match: re.Match) -> str:
        name = match.group("name")
        seen.add(name)
        if name not in sections:
            raise SystemExit(f"템플릿에 AUTO:{name} 마커가 있으나 렌더러가 없습니다")
        return f"<!-- AUTO:{name}:START -->\n{sections[name].strip()}\n<!-- AUTO:{name}:END -->"

    result = MARKER_RE.sub(replace, template)
    unused = sorted(set(sections) - seen)
    if unused:
        raise SystemExit(f"템플릿에 대응 마커가 없는 섹션: {unused}")
    return result


def main() -> int:
    refresh_activity = os.environ.get("REFRESH_ACTIVITY", "true").lower() == "true"

    now = datetime.now(KST)
    cached = load_json(CACHE, "활동 캐시")
    history = load_json(HISTORY, "연도별 기록") or {}
    empty = {"year": now.year, "as_of": "", "members": []}

    # 집계 연도는 실행 시점 기준으로 자동으로 넘어간다. 다만 push 로 트리거된
    # 실행은 활동을 갱신하지 않으므로, 해가 바뀐 직후에는 지난해 집계가 그대로
    # 남을 수 있다. 캐시 연도가 올해와 다르거나 지난해 기록이 아직 없으면
    # 트리거와 무관하게 갱신한다.
    if not refresh_activity:
        if cached and cached.get("year") != now.year:
            log(f"캐시가 {cached.get('year')}년 집계라 {now.year}년으로 강제 갱신합니다")
            refresh_activity = True
        elif missing_years(history, now):
            log(f"{missing_years(history, now)}년 기록이 없어 강제 갱신합니다")
            refresh_activity = True

    if refresh_activity:
        try:
            # 홈페이지 저장소는 활동 집계에만 필요하다. 갱신하지 않는 실행에서는
            # 아예 읽지 않으므로, 불필요한 호출도 실패 지점도 생기지 않는다.
            log(f"{SOURCE_REPO} 에서 멤버·프로젝트 목록을 읽는 중")
            members = fetch_yaml("_data/members.yml")
            lab_repos = lab_repositories(fetch_yaml("_data/projects.yml"))
            log(f"멤버 활동 수집 중 (연동 동의 {len(opted_in_members(members))}명)")

            # 지난 연도는 캐시가 아니라 API 에서 그해 전체를 다시 집계한다. 마지막
            # 주간 갱신부터 12월 31일까지의 기여가 빠지지 않고, 워크플로가 한동안
            # 멈춰 있었더라도 다음 실행에서 채워진다.
            recorded = dict(history)
            for year in unsettled_years(history, now):
                settled = now >= datetime(year + 1, SETTLE_MONTH, 1, tzinfo=KST)
                log(f"{year}년 합계를 기록하는 중 ({'확정' if settled else '잠정'})")
                rows = fetch_activity(members, lab_repos, year, now)
                recorded[str(year)] = {**summarize(rows), "final": settled}

            activity = {
                "year": now.year,
                # 데이터가 마지막으로 "바뀐" 날짜. 마지막으로 조회한 날짜가 아니다.
                # 내용이 동일하면 아래에서 캐시를 다시 쓰지 않기 때문이다.
                "as_of": now.strftime("%Y-%m-%d"),
                "members": fetch_activity(members, lab_repos, now.year, now),
            }

            # 여기까지 전부 성공한 뒤에만 파일을 쓴다. 중간에 실패하면 기록과
            # 캐시 모두 직전 상태로 남아 다음 실행에서 통째로 다시 시도된다.
            if recorded != history:
                write_json(HISTORY, recorded)
                history = recorded
            if cached and cached.get("members") == activity["members"] \
                    and cached.get("year") == activity["year"]:
                log("  · 활동 내역에 변화가 없어 캐시를 유지합니다")
                activity = cached
            else:
                write_json(CACHE, activity)
        except Exception as exc:  # 네트워크 / rate limit / 스키마 변경
            log(f"  ! 활동 갱신 실패: {exc}")
            if cached is None:
                log("  ! 폴백할 캐시가 없어 빈 섹션으로 렌더링합니다")
                activity = empty
            else:
                log(f"  · {cached.get('as_of')} 캐시를 재사용합니다")
                activity = cached
    elif cached is None:
        log("활동 갱신을 건너뛰었으나 캐시가 없어 빈 섹션으로 렌더링합니다")
        activity = empty
    else:
        log(f"활동 갱신 생략 — {cached.get('as_of')} 캐시 재사용")
        activity = cached

    rendered = fill_markers(
        TEMPLATE.read_text(encoding="utf-8"),
        {"ACTIVITY": render_activity(activity, history)},
    )
    if OUTPUT.exists() and OUTPUT.read_text(encoding="utf-8") == rendered:
        log("profile/README.md 는 이미 최신 상태입니다")
        return 0

    OUTPUT.write_text(rendered, encoding="utf-8")
    log("profile/README.md 를 갱신했습니다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
