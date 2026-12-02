"""RTG MMR Checker — Streamlit UI."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import plotly.graph_objects as go
import streamlit as st

KST = ZoneInfo("Asia/Seoul")


def now_kst() -> datetime:
    """Naive datetime in Asia/Seoul, independent of server timezone."""
    return datetime.now(KST).replace(tzinfo=None)

from deeplol_stats import DEEPLOL_HEADERS, fetch_flex_stats
try:
    from deeplol_stats import fetch_live_status
except ImportError:
    # Defensive: if the deployed deeplol_stats is from an older revision that
    # doesn't define fetch_live_status, fall back to a no-op so the rest of
    # the app still loads.
    fetch_live_status = None  # type: ignore
from blitz_stats import BLITZ_HEADERS
import gist_storage
from history import (
    append_record,
    group_by_summoner,
    group_by_summoner_queue,
    read_history,
)
from mmr_fetcher import DEFAULT_HEADERS, fetch_mmr_with_fallback

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
DEEPLOL_STATS_PATH = ROOT / "deeplol_stats.json"

# Both queues we now track per summoner, regardless of what config.json says.
QUEUE_TYPES = ["Ranked Solo", "Ranked Flex"]
QUEUE_LABEL = {"Ranked Solo": "솔로", "Ranked Flex": "자유"}
QUEUE_SHORT = {"Ranked Solo": "SOLO", "Ranked Flex": "FLEX"}
# Plotly dash style per queue so same-color lines (same summoner) stay
# distinguishable in the combined chart.
QUEUE_DASH = {"Ranked Solo": "solid", "Ranked Flex": "dash"}

PALETTE = [
    "#f59e0b", "#3b82f6", "#10b981", "#ef4444", "#a855f7",
    "#ec4899", "#06b6d4", "#84cc16", "#f97316", "#6366f1",
    "#14b8a6", "#eab308", "#8b5cf6", "#22d3ee",
]


def color_for(idx: int) -> str:
    return PALETTE[idx % len(PALETTE)]


# Per-owner hues in rainbow order: red → orange → yellow → green → blue → purple.
# Each tuple is (hue°, saturation%) — lightness is varied per summoner based
# on MMR rank within the owner.
OWNER_HUES: list[tuple[int, int]] = [
    (358, 78),  # red
    (28, 92),   # orange
    (48, 90),   # yellow
    (140, 60),  # green
    (215, 78),  # blue
    (278, 60),  # purple
]
# Fallback for >6 owners.
OWNER_HUE_FALLBACK = (200, 10)  # neutral gray-blue


def owner_summoner_color(owner_rank: int, mmr_rank: int, total: int) -> str:
    """Return an HSL color for a summoner, shaded by their MMR rank inside
    the owner's group. owner_rank picks the hue; mmr_rank=0 (highest MMR)
    gets the darkest/most-saturated shade, total-1 gets the lightest."""
    h, base_s = (
        OWNER_HUES[owner_rank]
        if 0 <= owner_rank < len(OWNER_HUES)
        else OWNER_HUE_FALLBACK
    )
    if total <= 1:
        return f"hsl({h}, {base_s}%, 55%)"
    # t=0 for top-MMR (deep, saturated), t=1 for bottom (light, pale).
    t = mmr_rank / (total - 1)
    lightness = 35.0 + t * 45.0          # 35% → 80%
    saturation = max(35.0, base_s - t * 22.0)  # base → ~base-22, floor 35
    return f"hsl({h}, {saturation:.0f}%, {lightness:.0f}%)"


def with_alpha(hex_color: str, alpha: float) -> str:
    """Accept either a #rrggbb hex or an hsl(...) string and return an
    rgba/hsla string with the given alpha."""
    if hex_color.startswith("hsl("):
        return "hsla" + hex_color[3:-1] + f", {alpha})"
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},{alpha})"


@st.cache_data(ttl=60)
def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def history_path() -> str:
    cfg = load_config()
    return str(ROOT / cfg.get("log_file", "mmr_history.csv"))


@st.cache_data(ttl=60, show_spinner=False)
def _hydrate_from_gist_once() -> dict:
    """Pull persistent state from the configured gist into local files.
    cache_data(ttl=60) re-runs at most once per minute, so the container
    picks up updates pushed by other sessions without waiting for a redeploy.
    """
    if not gist_storage.configured():
        return {"configured": False}
    h_ok, s_ok = gist_storage.hydrate_from_gist(
        history_path(), str(DEEPLOL_STATS_PATH)
    )
    return {"configured": True, "history_loaded": h_ok, "stats_loaded": s_ok}


def push_state_to_gist() -> tuple[bool, str]:
    """Push local state to gist. Returns (ok, reason). Merges with whatever
    is already in the gist first so concurrent sessions don't clobber each
    other's appends."""
    if not gist_storage.configured():
        return False, "gist secrets not configured (token/gist_id missing)"
    try:
        ok = gist_storage.push_with_merge(history_path(), str(DEEPLOL_STATS_PATH))
    except Exception as e:  # network / auth / etc.
        return False, f"push exception: {e}"
    return ok, "" if ok else "push returned False (auth failure or 4xx from GitHub)"


def get_summoners() -> list[dict]:
    return load_config()["summoners"]


def fetch_one_sync(summoner: dict, with_mmr: bool = True):
    """Fetch deeplol info (always) + optionally MMR for every queue in
    QUEUE_TYPES. Returns (mmr_results_dict, info_dict_or_None) where
    mmr_results_dict is {queue_type: MMRResult} — empty if MMR was skipped.
    When with_mmr=False the rankedkings calls are skipped entirely."""
    async def go():
        async with (
            httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=30.0) as mmr_client,
            httpx.AsyncClient(headers=BLITZ_HEADERS, timeout=15.0) as blitz_client,
            httpx.AsyncClient(headers=DEEPLOL_HEADERS, timeout=30.0) as dl_client,
        ):
            stats_task = asyncio.create_task(fetch_flex_stats(summoner, client=dl_client))
            if not with_mmr:
                stats = await stats_task
                return {}, stats
            mmr_tasks = {
                q: asyncio.create_task(
                    fetch_mmr_with_fallback(
                        summoner,
                        rk_client=mmr_client,
                        blitz_client=blitz_client,
                        queue_type=q,
                    )
                )
                for q in QUEUE_TYPES
            }
            stats = await stats_task
            mmr_results = {q: await t for q, t in mmr_tasks.items()}
            return mmr_results, stats
    return asyncio.run(go())


def load_deeplol_stats() -> dict:
    if not DEEPLOL_STATS_PATH.exists():
        return {}
    try:
        return json.loads(DEEPLOL_STATS_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_deeplol_stats(data: dict) -> None:
    DEEPLOL_STATS_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def update_deeplol_stats(summoner: dict, info: dict | None) -> None:
    """Persist the deeplol entry. `info` is a dict (level + optional flex
    fields) or None when the lookup itself failed."""
    data = load_deeplol_stats()
    key = f"{summoner['name']}#{summoner['tag']}"
    if not info:
        # Lookup failed entirely — drop any stale entry.
        if key in data:
            del data[key]
            save_deeplol_stats(data)
        return
    data[key] = {
        **info,
        "updated_at": now_kst().isoformat(timespec="seconds"),
    }
    save_deeplol_stats(data)


def record_if_ok(summoner: dict, mmr_results, stats=None) -> None:
    """Persist MMR (CSV, one row per queue) and deeplol info (JSON).
    `mmr_results` is a dict {queue_type: MMRResult} or {} when MMR was
    skipped by the throttle — the deeplol entry is still updated in that case."""
    ts = now_kst()
    for queue_type, result in (mmr_results or {}).items():
        if result is None or not result.ok or result.mmr is None:
            continue
        append_record(
            history_path(),
            summoner,
            result.mmr,
            ts,
            rank=result.rank,
            actual_mmr=result.actual_mmr,
            actual_rank=result.actual_rank,
            queue_type=queue_type,
        )
    update_deeplol_stats(summoner, stats)


def parse_history_for_chart(rows: list[dict]) -> tuple[list[str], list[int]]:
    xs, ys = [], []
    for r in rows:
        mmr = r.get("mmr", "").strip()
        if not mmr:
            continue
        try:
            ys.append(int(mmr))
            xs.append(r["timestamp"])
        except ValueError:
            continue
    return xs, ys


def render_combined_chart(
    summoners: list[dict],
    grouped_q: dict[tuple[str, str], list[dict]],
    x_range: tuple[str, str] | None = None,
    color_map: dict[str, str] | None = None,
):
    """Combined chart with one trace per (summoner, queue). Same color per
    summoner; dash style distinguishes queues (solid = Solo, dashed = Flex).
    Legend groups by summoner so the two queue entries sit together."""
    fig = go.Figure()

    def _latest_any_queue(s: dict) -> int:
        key = f"{s['name']}#{s['tag']}"
        best = -1
        for q in QUEUE_TYPES:
            for r in reversed(grouped_q.get((key, q), [])):
                raw = (r.get("mmr") or "").strip()
                if raw:
                    try:
                        best = max(best, int(raw))
                    except ValueError:
                        continue
                    break
        return best

    sorted_summoners = sorted(
        enumerate(summoners),
        key=lambda pair: _latest_any_queue(pair[1]),
        reverse=True,
    )
    for i, s in sorted_summoners:
        key = f"{s['name']}#{s['tag']}"
        c = (color_map or {}).get(key) or color_for(i)
        for q in QUEUE_TYPES:
            rows = grouped_q.get((key, q), [])
            if not rows:
                continue
            xs, ys = parse_history_for_chart(rows)
            if not xs:
                continue
            trace_name = f"{key} ({QUEUE_LABEL[q]})"
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines+markers",
                    name=trace_name,
                    legendgroup=key,
                    line=dict(color=c, width=2, dash=QUEUE_DASH[q]),
                    marker=dict(
                        size=7,
                        color=c,
                        symbol="circle" if q == "Ranked Solo" else "diamond",
                        line=dict(color="#0f1419", width=1),
                    ),
                    hovertemplate="%{x}<br>%{y} MMR<extra>" + trace_name + "</extra>",
                )
            )
    xaxis_kwargs: dict = {"title": ""}
    if x_range is not None:
        xaxis_kwargs["range"] = list(x_range)
    fig.update_layout(
        template="plotly_dark",
        height=480,
        margin=dict(l=40, r=40, t=20, b=40),
        xaxis=xaxis_kwargs,
        yaxis=dict(
            title="MMR",
            showgrid=True,
            dtick=50,
            gridcolor="rgba(255,255,255,0.18)",
            gridwidth=1,
            minor=dict(
                showgrid=True,
                dtick=10,
                gridcolor="rgba(255,255,255,0.05)",
                gridwidth=1,
            ),
        ),
        legend=dict(
            orientation="v",
            x=1.02,
            xanchor="left",
            y=1,
            yanchor="top",
            groupclick="togglegroup",
        ),
        hovermode="closest",
    )
    return fig


def render_sparkline(
    rows: list[dict],
    color: str,
    dash: str = "solid",
    height: int = 70,
):
    xs, ys = parse_history_for_chart(rows)
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=xs or [0],
            y=ys or [0],
            mode="lines+markers",
            line=dict(color=color, width=2, dash=dash),
            marker=dict(size=4, color=color, line=dict(color="#0f1419", width=1)),
            fill="tozeroy" if ys else None,
            fillcolor=with_alpha(color, 0.2) if ys else None,
            hovertemplate="%{x}<br>%{y} MMR<extra></extra>",
        )
    )

    annotations = []
    y_pad = 5
    if ys:
        max_v = max(ys)
        min_v = min(ys)
        max_idx = ys.index(max_v)
        min_idx = ys.index(min_v)
        annotations.append(dict(
            x=xs[max_idx], y=max_v, text=str(max_v),
            showarrow=False, yshift=8, xanchor="center",
            font=dict(size=9, color="#e8eef5"),
        ))
        if max_v != min_v:
            annotations.append(dict(
                x=xs[min_idx], y=min_v, text=str(min_v),
                showarrow=False, yshift=-8, xanchor="center",
                font=dict(size=9, color="#8a96a8"),
            ))
            y_pad = max(8, (max_v - min_v) * 0.25)

    fig.update_layout(
        template="plotly_dark",
        height=height,
        margin=dict(l=4, r=4, t=10, b=10),
        showlegend=False,
        xaxis=dict(visible=False),
        yaxis=dict(
            visible=False,
            range=[min(ys) - y_pad, max(ys) + y_pad] if ys else [0, 1],
        ),
        plot_bgcolor="rgba(0,0,0,0)",
        paper_bgcolor="rgba(0,0,0,0)",
        annotations=annotations,
    )
    return fig


def _compat_queues(entry: dict) -> dict:
    """Return the `queues` sub-dict, synthesizing one from legacy top-level
    flex fields so old gist entries still render while in transition."""
    queues = entry.get("queues")
    if isinstance(queues, dict):
        return queues
    if entry.get("games"):
        return {
            "Ranked Flex": {
                k: entry[k]
                for k in (
                    "games", "wins", "losses", "winrate",
                    "avg_kills", "avg_deaths", "avg_assists", "kda",
                )
                if k in entry
            }
        }
    return {}


def format_seconds(s: float) -> str:
    s = int(round(max(0, s)))
    if s < 60:
        return f"{s}초"
    return f"{s // 60}분 {s % 60}초" if s % 60 else f"{s // 60}분"


def relative_time_kor(ts_epoch: int | float | None) -> str | None:
    """'5분 전' / '2시간 전' / '3일 전' / '2주 전' etc. None if input is None."""
    if not ts_epoch:
        return None
    try:
        ts = datetime.fromtimestamp(int(ts_epoch), tz=KST).replace(tzinfo=None)
    except (ValueError, OSError, OverflowError):
        return None
    diff = (now_kst() - ts).total_seconds()
    if diff < 0:
        return "방금"
    if diff < 60:
        return "방금"
    if diff < 3600:
        return f"{int(diff // 60)}분 전"
    if diff < 86400:
        return f"{int(diff // 3600)}시간 전"
    if diff < 86400 * 7:
        return f"{int(diff // 86400)}일 전"
    if diff < 86400 * 30:
        return f"{int(diff // (86400 * 7))}주 전"
    if diff < 86400 * 365:
        return f"{int(diff // (86400 * 30))}달 전"
    return f"{int(diff // (86400 * 365))}년 전"


# ---- UI -------------------------------------------------------------

st.set_page_config(page_title="RTG MMR Checker", page_icon="🎮", layout="wide")

# Slim down default Streamlit padding so the layout feels denser.
st.markdown(
    """
    <style>
    .block-container { padding-top: 1.5rem; padding-bottom: 2rem; }
    div[data-testid="stMetricValue"] { font-size: 28px; color: #f59e0b; }
    div[data-testid="column"] > div { gap: 0.25rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

_hydrate_status = _hydrate_from_gist_once()
# Warn loudly if gist persistence isn't working — otherwise every refresh
# quietly writes to a local file that vanishes on container restart, and
# the app reverts to the committed repo snapshot on the next page load.
if not _hydrate_status.get("configured"):
    st.error(
        "⚠️ Gist 연동 secrets 미설정 — refresh 결과가 저장되지 않고 "
        "컨테이너 재시작 시 사라집니다. Streamlit Cloud > Manage app > "
        "Secrets 에 `[gist] token=... gist_id=...` 를 설정하세요."
    )
elif not _hydrate_status.get("history_loaded"):
    st.warning(
        "⚠️ Gist에서 mmr_history를 읽지 못했습니다. token이 만료됐거나 "
        "권한이 부족할 수 있어요. 이 상태에서 refresh 하면 이후 앱 재시작 "
        "시 오늘 데이터가 사라질 수 있습니다."
    )

summoners = get_summoners()
hist_rows = read_history(history_path())
grouped = group_by_summoner(hist_rows)
grouped_by_queue = group_by_summoner_queue(hist_rows)
deeplol_all = load_deeplol_stats()


def _latest_mmr_in_queue(key: str, queue: str) -> int:
    """Latest recorded MMR for a (summoner, queue) pair. -1 if none."""
    for r in reversed(grouped_by_queue.get((key, queue), [])):
        raw = (r.get("mmr") or "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                continue
    return -1


def _last_mmr(s: dict) -> int:
    """Max latest MMR across all queues, for sorting cards. -1 when a
    summoner has no history in either queue."""
    key = f"{s['name']}#{s['tag']}"
    best = -1
    for q in QUEUE_TYPES:
        v = _latest_mmr_in_queue(key, q)
        if v > best:
            best = v
    return best


# Group summoners by owner; within each owner sort by MMR desc.
by_owner: dict[str, list[tuple[int, dict]]] = {}
for _idx, _s in enumerate(summoners):
    by_owner.setdefault(_s.get("owner", "(no owner)"), []).append((_idx, _s))
for _o in by_owner:
    by_owner[_o].sort(key=lambda t: _last_mmr(t[1]), reverse=True)

# Owner sections ordered by summoner count desc, then owner name.
ordered_owners = sorted(by_owner.keys(), key=lambda o: (-len(by_owner[o]), o))

# Build per-summoner color: owner hue + lightness shaded by MMR rank.
color_by_key: dict[str, str] = {}
for _owner_rank, _owner in enumerate(ordered_owners):
    _group = by_owner[_owner]
    for _mmr_rank, (_idx, _s) in enumerate(_group):
        _key = f"{_s['name']}#{_s['tag']}"
        color_by_key[_key] = owner_summoner_color(
            _owner_rank, _mmr_rank, len(_group)
        )


@st.cache_data(ttl=60, show_spinner="deeplol 정보 갱신 중…")
def refresh_deeplol_cached(
    summoner_tuples: tuple[tuple[str, str, str], ...]
) -> dict[str, dict]:
    """Pull fresh level / last_played / flex aggregate from deeplol for every
    summoner in parallel. Cached at 60s so each page load refreshes the
    visible info even without a manual Refresh click. Returns {key: info}.
    """
    async def go():
        async with httpx.AsyncClient(headers=DEEPLOL_HEADERS, timeout=20.0) as c:
            tasks = [
                fetch_flex_stats(
                    {"name": n, "tag": t, "region": r}, client=c
                )
                for n, t, r in summoner_tuples
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        out: dict[str, dict] = {}
        for (n, t, _r), info in zip(summoner_tuples, results):
            if isinstance(info, Exception) or not info:
                continue
            out[f"{n}#{t}"] = info
        return out
    return asyncio.run(go())


@st.cache_data(ttl=30, show_spinner=False)
def fetch_live_statuses_cached(puuid_region_pairs: tuple[tuple[str, str], ...]) -> dict[str, bool]:
    """Concurrently check live-game status for many summoners. TTL 30s so
    cards show fresh in-game state without hammering deeplol on every
    rerun. Returns {puu_id: bool}."""
    if fetch_live_status is None:
        return {}

    async def go():
        async with httpx.AsyncClient(headers=DEEPLOL_HEADERS, timeout=10.0) as c:
            tasks = [fetch_live_status(p, r, client=c) for p, r in puuid_region_pairs]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        out: dict[str, bool] = {}
        for (p, _), res in zip(puuid_region_pairs, results):
            out[p] = bool(res) and not isinstance(res, Exception)
        return out
    return asyncio.run(go())


# Auto-refresh deeplol level / last_played / flex aggregate on every page
# load (60s TTL). The result overlays the gist-hydrated deeplol_all so cards
# always show recent data without requiring a manual Refresh click.
_summoner_tuples = tuple((s["name"], s["tag"], s["region"]) for s in summoners)
_fresh_deeplol = refresh_deeplol_cached(_summoner_tuples)
for _k, _fresh in _fresh_deeplol.items():
    _existing = deeplol_all.get(_k, {})
    _merged = {**_existing, **_fresh}
    # Preserve cached last_played_at when fresh fetch transiently returns no
    # matches (deeplol sometimes serves an empty match list for a few seconds).
    if "last_played_at" not in _fresh and _existing.get("last_played_at"):
        _merged["last_played_at"] = _existing["last_played_at"]
    # Per-queue KDA merge: union across queues so dropping one queue in a
    # fetch doesn't clobber the other's cached stats.
    if "queues" in _fresh or "queues" in _existing:
        _merged["queues"] = {
            **(_existing.get("queues") or {}),
            **(_fresh.get("queues") or {}),
        }
    deeplol_all[_k] = _merged

# Build (puu_id, region) pairs for summoners that have a cached puu_id.
_pairs: list[tuple[str, str]] = []
for s in summoners:
    key = f"{s['name']}#{s['tag']}"
    entry = deeplol_all.get(key) or {}
    if entry.get("puu_id"):
        _pairs.append((entry["puu_id"], s["region"]))
live_by_puuid = (
    fetch_live_statuses_cached(tuple(_pairs)) if _pairs else {}
)

# Header row
header_left, header_right = st.columns([4, 1])
def _fmt_ts(ts: str) -> str:
    """Render an ISO timestamp from CSV as 'YYYY-MM-DD HH:MM' (KST)."""
    try:
        return datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return ts


with header_left:
    st.title("RTG MMR Checker")
    if hist_rows:
        latest = max(r["timestamp"] for r in hist_rows)
        st.caption(
            f"Last update: {_fmt_ts(latest)} (KST)  ·  "
            f"예상 ~{format_seconds(len(summoners) * 7)} (솔로+자유)"
        )
    else:
        st.caption("No data yet")

with header_right:
    st.write("")  # vertical spacer
    refresh_all_clicked = st.button(
        "Refresh All", type="primary", use_container_width=True
    )

REFRESH_THROTTLE_MIN = 10


def _last_refresh_age_min(summoner: dict) -> float | None:
    """Minutes since the most recent CSV record for this summoner. None if no
    record exists or the timestamp can't be parsed."""
    rows = grouped.get(f"{summoner['name']}#{summoner['tag']}", [])
    if not rows:
        return None
    try:
        ts = datetime.fromisoformat(rows[-1]["timestamp"])
    except (ValueError, KeyError, TypeError):
        return None
    return (now_kst() - ts).total_seconds() / 60.0


# Refresh All flow
if refresh_all_clicked:
    fresh_summoners = []
    skipped: list[tuple[dict, float]] = []
    for s in summoners:
        age = _last_refresh_age_min(s)
        if age is not None and age < REFRESH_THROTTLE_MIN:
            skipped.append((s, age))
        else:
            fresh_summoners.append(s)

    if skipped and not fresh_summoners:
        st.info(
            f"{len(skipped)}명 모두 {REFRESH_THROTTLE_MIN}분 이내에 MMR 갱신됨 — "
            f"deeplol 정보(레벨/최근 플레이)만 갱신합니다."
        )
    elif skipped:
        st.info(
            f"{len(skipped)}명은 {REFRESH_THROTTLE_MIN}분 이내에 MMR 갱신되어 "
            f"deeplol 정보만 갱신 (나머지 {len(fresh_summoners)}명은 풀 갱신)"
        )
    progress = st.progress(0.0, text="Refreshing...")
    status = st.empty()
    start = time.time()
    ok_n = partial_n = fail_n = skip_n = 0
    total = len(summoners)
    skipped_set = {f"{s['name']}#{s['tag']}" for s, _ in skipped}
    for i, s in enumerate(summoners):
        key = f"{s['name']}#{s['tag']}"
        is_throttled = key in skipped_set
        # Throttled summoners still get a deeplol-only fetch so level /
        # last_played_at update — only the rankedkings MMR calls are skipped.
        mmr_results, stats = fetch_one_sync(s, with_mmr=not is_throttled)
        record_if_ok(s, mmr_results, stats)
        if is_throttled:
            skip_n += 1
        else:
            n_ok = sum(1 for r in mmr_results.values() if r and r.ok)
            n_total = len(mmr_results)
            if n_ok == n_total and n_total > 0:
                ok_n += 1
            elif n_ok > 0:
                partial_n += 1
            else:
                fail_n += 1
        elapsed = time.time() - start
        suffix = " (deeplol only)" if is_throttled else ""
        progress.progress(
            (i + 1) / total,
            text=f"({i+1}/{total}) {s['name']}#{s['tag']}{suffix}  ·  {format_seconds(elapsed)} 경과",
        )
    progress.empty()
    status.empty()
    elapsed = time.time() - start
    parts = [f"{ok_n} ok"]
    if partial_n:
        parts.append(f"{partial_n} partial")
    if fail_n:
        parts.append(f"{fail_n} failed")
    if skip_n:
        parts.append(f"{skip_n} deeplol-only")
    msg = f"Refresh complete ({format_seconds(elapsed)}): " + ", ".join(parts)
    (st.success if fail_n == 0 and partial_n == 0 else st.warning)(msg)
    pushed, reason = push_state_to_gist()
    if not pushed:
        st.error(
            f"⚠️ Gist에 저장 실패 — 이 세션 종료 후 데이터가 사라집니다. "
            f"이유: {reason}"
        )
    st.rerun()

# Combined comparison chart
st.subheader("Combined comparison")

RANGE_OPTIONS = {
    "전체": None,
    "최근 3달": 90,
    "최근 1달": 30,
    "최근 1주": 7,
}
selected_range = st.segmented_control(
    "기간",
    options=list(RANGE_OPTIONS.keys()),
    default="전체",
    label_visibility="collapsed",
    key="combined_range",
)
range_days = RANGE_OPTIONS.get(selected_range or "전체")


def _filter_by_range(rows: list[dict], days: int | None) -> list[dict]:
    """Filter rows to the window. Include one anchor point from before the
    cutoff so the chart can draw a connecting line into the window (otherwise
    summoners with a single in-window point would render as lone dots)."""
    if days is None:
        return rows
    cutoff = (now_kst() - timedelta(days=days)).isoformat(timespec="seconds")
    in_range, before = [], []
    for r in rows:
        if (r.get("timestamp") or "") >= cutoff:
            in_range.append(r)
        else:
            before.append(r)
    if in_range and before:
        return [before[-1]] + in_range
    return in_range


grouped_q_for_chart = {
    k: _filter_by_range(v, range_days) for k, v in grouped_by_queue.items()
}
chart_x_range: tuple[str, str] | None = None
if range_days is not None:
    _now = now_kst()
    chart_x_range = (
        (_now - timedelta(days=range_days)).isoformat(timespec="seconds"),
        _now.isoformat(timespec="seconds"),
    )
st.plotly_chart(
    render_combined_chart(
        summoners,
        grouped_q_for_chart,
        x_range=chart_x_range,
        color_map=color_by_key,
    ),
    use_container_width=True,
)
st.caption("실선 = 솔로랭크 · 점선 = 자유랭크 (범례를 클릭하면 같은 색 두 큐가 함께 토글됩니다)")

def _render_queue_section(
    queue_type: str,
    queue_rows: list[dict],
    card_color: str,
    queue_kda: dict | None,
    idx: int,
    card_key: str,
):
    """Render a single queue's slice of a summoner card: MMR big number,
    delta, rank, actual rank, sparkline, KDA line."""
    label = QUEUE_LABEL[queue_type]
    dash = QUEUE_DASH[queue_type]
    last = queue_rows[-1] if queue_rows else None

    st.markdown(
        f"<div style='font-size:10px;color:#8a96a8;letter-spacing:0.08em;"
        f"text-transform:uppercase;margin-bottom:2px;'>{label}</div>",
        unsafe_allow_html=True,
    )

    if last and last.get("mmr", "").strip():
        # Health (mmr - actual_mmr)
        health_html = ""
        try:
            mmr_n = int(last["mmr"])
            actual_n = int(last.get("actual_mmr", "").strip())
            diff = mmr_n - actual_n
            color = "#10b981" if diff >= 0 else "#ef4444"
            sign = "+" if diff >= 0 else ""
            health_html = (
                f"<span style='font-size:12px;color:{color};"
                f"font-weight:600;margin-left:4px;'>"
                f"({sign}{diff})</span>"
            )
        except (ValueError, AttributeError):
            pass

        # Delta against latest different MMR for this queue.
        delta_html = ""
        try:
            cur_mmr = int(last["mmr"])
            prev_mmr = None
            prev_ts = None
            for r in reversed(queue_rows[:-1]):
                raw = (r.get("mmr") or "").strip()
                if not raw:
                    continue
                try:
                    v = int(raw)
                except ValueError:
                    continue
                if v != cur_mmr:
                    prev_mmr = v
                    prev_ts = r.get("timestamp")
                    break
            if prev_mmr is not None:
                d = cur_mmr - prev_mmr
                arrow = "▲" if d > 0 else "▼"
                dc = "#10b981" if d > 0 else "#ef4444"
                sgn = "+" if d > 0 else ""
                title = (
                    f"directly previous {prev_mmr} at {prev_ts}"
                    if prev_ts else ""
                )
                delta_html = (
                    f"<span title='{title}' "
                    f"style='font-size:11px;color:{dc};font-weight:600;"
                    f"margin-left:4px;'>{arrow}{sgn}{d}</span>"
                )
        except (ValueError, AttributeError, KeyError):
            pass

        st.markdown(
            f"<div style='line-height:1;margin-bottom:2px;'>"
            f"<span style='font-size:24px;font-weight:700;color:{card_color};'>"
            f"{last['mmr']}</span>"
            f"{health_html}{delta_html}"
            f"</div>",
            unsafe_allow_html=True,
        )

        if last.get("rank"):
            st.markdown(
                f"<div style='font-size:11px;color:#a0acbf;line-height:1.2;'>"
                f"{last['rank']}</div>",
                unsafe_allow_html=True,
            )

        if last.get("actual_mmr", "").strip() and last.get("actual_rank", "").strip():
            st.markdown(
                f"<div style='font-size:13px;color:#f1f5f9;"
                f"font-weight:700;line-height:1.3;margin-top:3px;'>"
                f"<span style='font-size:9px;color:#8a96a8;"
                f"font-weight:500;letter-spacing:0.04em;"
                f"text-transform:uppercase;margin-right:3px;'>actual</span>"
                f"<span>{last['actual_mmr']}</span>"
                f"<span style='color:#8a96a8;font-weight:400;'> · </span>"
                f"<span>{last['actual_rank']}</span>"
                f"</div>",
                unsafe_allow_html=True,
            )

        st.plotly_chart(
            render_sparkline(queue_rows, card_color, dash=dash, height=60),
            use_container_width=True,
            config={"displayModeBar": False},
            key=f"spark-{idx}-{queue_type}",
        )
    else:
        st.markdown(
            "<div style='font-size:20px;color:#8a96a8;line-height:1.6;'>—</div>"
            "<div style='font-size:11px;color:#8a96a8;'>기록 없음</div>",
            unsafe_allow_html=True,
        )

    if queue_kda and queue_kda.get("games"):
        games = queue_kda["games"]
        wins = queue_kda.get("wins", 0)
        losses = queue_kda.get("losses", 0)
        wr = queue_kda.get("winrate", 0)
        kda = queue_kda.get("kda", 0)
        wr_color = "#10b981" if wr >= 50 else "#ef4444"
        kda_color = (
            "#10b981" if kda >= 2.5
            else "#ef4444" if kda < 1.5
            else "#e8eef5"
        )
        st.markdown(
            f"<div style='font-size:10px;color:#a0acbf;line-height:1.35;"
            f"margin-top:4px;'>"
            f"<span>{games}전 </span>"
            f"<span style='color:#10b981;'>{wins}승</span>"
            f"<span style='color:#ef4444;'>{losses}패</span><br>"
            f"<span style='color:{wr_color};font-weight:600;'>{wr:.0f}%</span>"
            f" · "
            f"<span style='color:{kda_color};font-weight:600;'>{kda:.2f} KDA</span>"
            f"</div>",
            unsafe_allow_html=True,
        )


# Per-owner cards — by_owner / ordered_owners / color_by_key already built above.
for owner in ordered_owners:
    group = by_owner[owner]
    st.markdown(f"##### {owner} ({len(group)})")
    cols_per_row = 3
    for row_start in range(0, len(group), cols_per_row):
        row = group[row_start : row_start + cols_per_row]
        cols = st.columns(cols_per_row)
        for col, (idx, s) in zip(cols, row):
            with col:
                with st.container(border=True):
                    key = f"{s['name']}#{s['tag']}"
                    all_rows = grouped.get(key, [])
                    last_any = all_rows[-1] if all_rows else None

                    info = deeplol_all.get(key) or {}
                    queues_kda = _compat_queues(info)
                    level = info.get("level")
                    level_badge = (
                        f" <span style='font-size:11px;color:#a0acbf;"
                        f"background:#1a2028;padding:1px 6px;border-radius:8px;"
                        f"margin-left:4px;'>Lv.{level}</span>"
                        if level
                        else ""
                    )
                    in_game = bool(
                        info.get("puu_id")
                        and live_by_puuid.get(info["puu_id"])
                    )
                    ingame_badge = (
                        " <span title='현재 게임 중' style='font-size:11px;"
                        "color:#fff;background:#ef4444;padding:1px 6px;"
                        "border-radius:8px;margin-left:4px;font-weight:600;'>"
                        "🔴 In Game</span>"
                        if in_game
                        else ""
                    )
                    last_played_html = ""
                    if not in_game:
                        rel = relative_time_kor(info.get("last_played_at"))
                        if rel:
                            last_played_html = (
                                f" <span title='마지막 게임 종료' "
                                f"style='font-size:11px;color:#a0acbf;"
                                f"background:#1a2028;padding:1px 6px;"
                                f"border-radius:8px;margin-left:4px;'>"
                                f"🕒 {rel}</span>"
                            )
                    st.markdown(
                        f"**{s['name']}**  `#{s['tag']}`"
                        f"{level_badge}{ingame_badge}{last_played_html}",
                        unsafe_allow_html=True,
                    )
                    st.caption(s["region"])

                    card_color = color_by_key.get(key, color_for(idx))

                    solo_col, flex_col = st.columns(2)
                    with solo_col:
                        _render_queue_section(
                            "Ranked Solo",
                            grouped_by_queue.get((key, "Ranked Solo"), []),
                            card_color,
                            queues_kda.get("Ranked Solo"),
                            idx,
                            key,
                        )
                    with flex_col:
                        _render_queue_section(
                            "Ranked Flex",
                            grouped_by_queue.get((key, "Ranked Flex"), []),
                            card_color,
                            queues_kda.get("Ranked Flex"),
                            idx,
                            key,
                        )

                    btn_col, time_col = st.columns([1, 1])
                    with btn_col:
                        clicked = st.button("Refresh", key=f"r-{idx}")
                    with time_col:
                        if last_any:
                            st.caption(last_any["timestamp"])

                    if clicked:
                        age = _last_refresh_age_min(s)
                        throttled = age is not None and age < REFRESH_THROTTLE_MIN
                        with st.spinner(
                            f"Refreshing {key}..."
                            + (" (deeplol only)" if throttled else "")
                        ):
                            mmr_results, stats = fetch_one_sync(
                                s, with_mmr=not throttled
                            )
                            record_if_ok(s, mmr_results, stats)
                            pushed, reason = push_state_to_gist()
                        if not pushed:
                            st.error(f"⚠️ Gist 저장 실패: {reason}")
                        if throttled:
                            st.info(
                                f"MMR은 {age:.1f}분 전 갱신되어 skip — "
                                f"deeplol 정보(레벨/최근 플레이)만 갱신됨."
                            )
                        else:
                            ok_queues = [
                                QUEUE_LABEL[q]
                                for q, r in (mmr_results or {}).items()
                                if r and r.ok
                            ]
                            fail_queues = [
                                QUEUE_LABEL[q]
                                for q, r in (mmr_results or {}).items()
                                if not (r and r.ok)
                            ]
                            if ok_queues and not fail_queues:
                                st.success(f"MMR 갱신: {', '.join(ok_queues)}")
                            elif ok_queues:
                                st.warning(
                                    f"일부 갱신: {', '.join(ok_queues)} ok · "
                                    f"{', '.join(fail_queues)} 실패"
                                )
                            else:
                                st.error("모든 큐 갱신 실패")
                        st.rerun()
