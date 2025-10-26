"""Streamlit 앱: 코웨이 모델 실시간 검색 + coway-m.com 상세 요금 크롤러.

이 앱은 사용자가 입력한 모델명을 기준으로 coway-m.com 사이트의 검색
결과에서 제품 idx를 찾아낸 뒤, 상세 페이지를 호출해 의무기간별 렌탈료,
현재가/정상가, 주요 특징 리스트 등을 실시간으로 보여 준다.

필수 라이브러리: streamlit, requests
선택(추가 파싱 안정성 강화 시): beautifulsoup4
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Dict, List, Optional

import requests
import streamlit as st


LISTING_URL = "https://coway-m.com/?keyword={query}"
DETAIL_URL = "https://coway-m.com/water-care/?idx={idx}"

UA_HEADER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    )
}

LOCAL_DATA_PATH = Path("새 텍스트 문서.txt")


@dataclass
class SearchResult:
    idx: int
    name: str
    price: Optional[int] = None
    original_price: Optional[int] = None
    image_url: Optional[str] = None
    raw: Dict[str, object] = None  # type: ignore[assignment]


@dataclass
class RentalPlan:
    years: Optional[int]
    monthly: Optional[str]
    note: Optional[str]


@dataclass
class DetailData:
    source: str
    title: Optional[str]
    current_price: Optional[str]
    original_price: Optional[str]
    rental_plans: List[RentalPlan]
    summary: List[str]
    total_costs: List[str]


def _strip_html(raw: str) -> str:
    """Remove HTML tags and collapse whitespace."""

    text = re.sub(r"<[^>]+>", " ", raw)
    text = unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _parse_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(str(value).replace(",", ""))
    except ValueError:
        return None


def _calc_yearly(monthly: Optional[str]) -> str:
    if not monthly:
        return "정보 없음"
    digits = re.sub(r"[^0-9]", "", str(monthly))
    if not digits:
        return "정보 없음"
    amount = int(digits)
    return f"{amount * 12:,}원"


def _lookup_total(entries: List[str], years: Optional[int]) -> str:
    if not entries or not years:
        return "정보 없음"
    pattern = re.compile(rf"{years}년[^0-9]*(\d{{1,3}}(?:,\d{{3}})*원)")
    for entry in entries:
        for part in entry.split("/"):
            match = pattern.search(part)
            if match:
                return match.group(1)
    return "정보 없음"


@st.cache_data(show_spinner=False)
def load_local_products() -> List[Dict[str, str]]:
    if not LOCAL_DATA_PATH.exists():
        return []

    raw = LOCAL_DATA_PATH.read_text(encoding="utf-8")
    products: List[Dict[str, str]] = []

    item_pattern = re.compile(
        r'<li[^>]*id="large_li_(\d+)"[^>]*data-ec-product="([^"]+)"',
        re.S,
    )

    for prdno, data_blob in item_pattern.findall(raw):
        try:
            data = json.loads(unescape(data_blob))
        except json.JSONDecodeError:
            continue

        product_name = data.get("prdNm")
        model_name = data.get("modelNm")
        model_no = data.get("modelNo")
        category = data.get("category")
        product_code = data.get("prdCd")

        image_match = re.search(
            rf'id="basic_saveimgloc_{prdno}"[^>]*value="([^"]+)"', raw
        )
        image = image_match.group(1) if image_match else None

        search_text = " ".join(
            filter(
                None,
                [
                    str(product_name or ""),
                    str(model_name or ""),
                    str(model_no or ""),
                    str(category or ""),
                    str(product_code or ""),
                ],
            )
        ).lower()

        products.append(
            {
                "prdNo": prdno,
                "productName": product_name,
                "modelName": model_name,
                "modelNo": model_no,
                "category": category,
                "productCode": product_code,
                "image": image,
                "searchText": search_text,
            }
        )

    return products


def filter_local_products(products: List[Dict[str, str]], query: str) -> List[Dict[str, str]]:
    tokens = [token for token in query.lower().split() if token]
    if not tokens:
        return []
    return [
        product
        for product in products
        if all(token in product.get("searchText", "") for token in tokens)
    ]


def pick_best_result(
    results: List[SearchResult],
    product: Optional[Dict[str, str]],
) -> SearchResult:
    if not results:
        raise ValueError("검색 결과가 없습니다.")
    if not product:
        return results[0]

    candidates = [
        str(product.get("modelNo", "")).lower(),
        str(product.get("productName", "")).lower(),
        str(product.get("modelName", "")).lower(),
    ]

    for result in results:
        name_lower = result.name.lower()
        if any(token and token in name_lower for token in candidates):
            return result

    return results[0]


@st.cache_data(show_spinner=False)
def fetch_search_results(query: str) -> List[SearchResult]:
    """Fetch search results from coway-m.com and parse product metadata."""

    if not query:
        return []

    resp = requests.get(LISTING_URL.format(query=query), headers=UA_HEADER, timeout=10)
    resp.raise_for_status()
    html = resp.text

    pattern = re.compile(r"data-product-properties='([^']+)'", re.S)
    results: List[SearchResult] = []
    seen: set[int] = set()

    for encoded in pattern.findall(html):
        decoded = unescape(encoded)
        try:
            data = json.loads(decoded)
        except json.JSONDecodeError:
            continue

        idx = int(data.get("idx"))
        if idx in seen:
            continue
        seen.add(idx)

        price = data.get("price")
        if isinstance(price, str):
            price = _parse_int(price)

        original = data.get("original_price")
        if isinstance(original, str):
            original = _parse_int(original)

        results.append(
            SearchResult(
                idx=idx,
                name=str(data.get("name", "")),
                price=price if isinstance(price, int) else None,
                original_price=original if isinstance(original, int) else None,
                image_url=data.get("image_url") if isinstance(data.get("image_url"), str) else None,
                raw=data,
            )
        )

    return results


@st.cache_data(show_spinner=False)
def fetch_detail(idx: int) -> DetailData:
    """Fetch detail page for given idx and extract pricing information."""

    resp = requests.get(DETAIL_URL.format(idx=idx), headers=UA_HEADER, timeout=10)
    resp.raise_for_status()
    html = resp.text

    # Title
    title_match = re.search(r'<div class="view_tit[^>]*>(.*?)</div>', html, re.S)
    title = _strip_html(title_match.group(1)) if title_match else None

    # Prices
    real_match = re.search(r'class="real_price[^>]*">([^<]+)</span>', html)
    current_price = _strip_html(real_match.group(1)) if real_match else None

    original_match = re.search(r'class="sale_price[^>]*">([^<]+)</span>', html)
    original_price = _strip_html(original_match.group(1)) if original_match else None

    # Rental plan blocks
    summary_section_match = re.search(
        r'<div class="goods_summary[^>]*>\s*<div class="fr-view">(.*?)</div>\s*</div>',
        html,
        re.S,
    )
    rental_plans: List[RentalPlan] = []
    summary_section = summary_section_match.group(1) if summary_section_match else ""

    block_pattern = re.compile(
        r'<p>\s*<span[^>]*><strong>([^<]+)</strong></span>\s*</p>(.*?)((?=<p><span[^>]*><strong>)|$)',
        re.S,
    )
    blocks: Dict[str, str] = {}
    for heading, content, _ in block_pattern.findall(summary_section):
        blocks[_strip_html(heading)] = content

    def parse_list(block_name: str) -> List[str]:
        content = blocks.get(block_name)
        if not content:
            return []
        items = []
        for li_html in re.findall(r'<li[^>]*>(.*?)</li>', content, re.S):
            text = _strip_html(li_html)
            if text:
                items.append(text)
        return items

    for years in (7, 6, 5, 3):
        block_name = f"{years}년 의무기간"
        content = blocks.get(block_name)
        if not content:
            continue
        li_match = re.search(r'<li[^>]*>(.*?)</li>', content, re.S)
        note_text = _strip_html(li_match.group(1)) if li_match else _strip_html(content)
        monthly_match = re.search(r'(\d{1,3}(?:,\d{3})*)\s*원', note_text)
        monthly = f"{monthly_match.group(1)}원" if monthly_match else None
        rental_plans.append(RentalPlan(years=years, monthly=monthly, note=note_text))

    summary_items = parse_list("상품 요약 설명") + parse_list("AI추천 해시태그")
    total_costs = parse_list("렌탈료 총합(렌탈 등록비 할인혜택 적용,프로모션 적용 기준)")

    return DetailData(
        source=DETAIL_URL.format(idx=idx),
        title=title,
        current_price=current_price,
        original_price=original_price,
        rental_plans=rental_plans,
        summary=summary_items,
        total_costs=total_costs,
    )


def format_price(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    return f"{value:,}원"


def main() -> None:
    st.set_page_config(page_title="코웨이 모델 검색", layout="centered")
    st.title("코웨이 모델 실시간 검색")
    st.markdown(
        """
        <style>
        .tag-chip {
            display:inline-flex;
            align-items:center;
            padding:6px 12px;
            margin:4px 6px 0 0;
            border-radius:999px;
            background:#0ea5e922;
            color:#0369a1;
            font-weight:600;
            font-size:15px;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    with st.form("search_form"):
        input_col, button_col = st.columns([4, 1])
        query = input_col.text_input(
            "모델명 또는 제품명을 입력하세요",
            placeholder="예: CHPI-7420N, 아이콘 얼음정수기",
            label_visibility="visible",
        )
        submit = button_col.form_submit_button("검색", use_container_width=True)

    if submit:
        submitted = query.strip()
        if not submitted:
            st.warning("검색어를 입력해 주세요.")
            st.stop()
        st.session_state["search_query"] = submitted
        st.session_state.pop("local_select", None)

    if "search_query" not in st.session_state:
        st.info("모델명을 입력하고 검색을 눌러 주세요.")
        return

    clean_query = st.session_state["search_query"]
    local_products = load_local_products()
    local_matches = filter_local_products(local_products, clean_query) if local_products else []

    selected_product: Optional[Dict[str, str]] = None
    choice: Optional[SearchResult] = None
    search_query_used = clean_query

    if local_matches:
        local_matches = sorted(
            local_matches,
            key=lambda p: (p.get("productName") or "", p.get("modelNo") or ""),
        )
        st.markdown(f"**로컬 검색 결과 ({len(local_matches)}건)**")
        if len(local_matches) == 1:
            selected_product = local_matches[0]
            st.caption(
                f"자동 선택: {selected_product.get('productName','')}"
                f" ({selected_product.get('modelNo','')})"
            )
        else:
            options_map = {
                f"{item.get('productName','')} ({item.get('modelNo','')})": item
                for item in local_matches[:100]
            }
            selected_label = st.radio(
                "모델을 선택하세요",
                list(options_map.keys()),
                key="local_select",
            )
            selected_product = options_map[selected_label]

        search_query_used = (
            selected_product.get("modelNo")
            or selected_product.get("productName")
            or clean_query
        )

        with st.spinner("모델 매칭 중..."):
            choice_candidates = fetch_search_results(search_query_used)
            if not choice_candidates and selected_product.get("productName"):
                choice_candidates = fetch_search_results(str(selected_product.get("productName")))

        if not choice_candidates:
            st.error("coway-m에서 해당 모델을 찾지 못했습니다. 검색어를 더 구체적으로 입력해 주세요.")
            return

        choice = pick_best_result(choice_candidates, selected_product)
    else:
        with st.spinner("검색 중..."):
            results = fetch_search_results(clean_query)

        if not results:
            st.error("검색 결과가 없습니다. 다른 키워드로 다시 시도해 보세요.")
            return

        options = {
            f"{item.name} (idx: {item.idx})": item for item in results
        }
        choice_label = st.selectbox("결과를 선택하세요", list(options.keys()))
        choice = options[choice_label]

        if local_products:
            target_name = choice.name.lower()
            selected_product = next(
                (
                    product
                    for product in local_products
                    if product.get("modelNo")
                    and str(product.get("modelNo")).lower() in target_name
                ),
                None,
            )

    if choice is None:
        st.error("선택된 결과가 없습니다.")
        return

    st.subheader("검색 요약")
    summary_left, summary_right = st.columns([2, 1], gap="large")
    with summary_left:
        display_name = (
            selected_product.get("productName") if selected_product else choice.name
        )
        model_no = selected_product.get("modelNo") if selected_product else None

        st.markdown(f"**제품명** : {display_name}")
        if model_no:
            st.markdown(f"**모델명** : {model_no}")
        price_text = []
        now = format_price(choice.price)
        original = format_price(choice.original_price)
        if now:
            price_text.append(f"월 렌탈료 {now}")
        if original and original != now:
            price_text.append(f"정상가 {original}")
        if price_text:
            st.markdown("**검색 페이지 표기 요금** : " + " / ".join(price_text))
        st.markdown(
            f"**검색 URL** : [{LISTING_URL.format(query=search_query_used)}]"
            f"({LISTING_URL.format(query=search_query_used)})"
        )
    with summary_right:
        image_src = choice.image_url
        if not image_src and selected_product:
            image_src = selected_product.get("image")
        if image_src:
            st.image(image_src, caption="검색 썸네일", use_container_width=True)
        else:
            st.info("썸네일 이미지가 없습니다.")

    with st.spinner("상세 정보를 불러오는 중..."):
        detail = fetch_detail(choice.idx)

    st.subheader("상세 정보")
    if detail.title:
        st.markdown(f"**상세 페이지 제목**: {detail.title}")

    price_line = []
    if detail.current_price:
        price_line.append(f"현재가 {detail.current_price}")
    if detail.original_price and detail.original_price != detail.current_price:
        price_line.append(f"정상가 {detail.original_price}")
    if price_line:
        st.markdown("**공식 페이지 표기 가격**: " + " / ".join(price_line))

    if detail.rental_plans:
        st.markdown("**의무기간별 월 렌탈료**")
        plan_rows = [
            {
                "기간": f"{plan.years}년" if plan.years else "-",
                "월 요금": plan.monthly or "-",
                "1년 요금": _calc_yearly(plan.monthly) if plan.monthly else "정보 없음",
                "총 요금": _lookup_total(detail.total_costs, plan.years) if plan.years else "정보 없음",
            }
            for plan in sorted(detail.rental_plans, key=lambda p: p.years or 0)
        ]
        st.table(plan_rows)

    if detail.summary:
        st.markdown("**상품 요약 / 해시태그**")
        chip_html = "".join(f"<span class='tag-chip'>{text}</span>" for text in detail.summary)
        st.markdown(chip_html, unsafe_allow_html=True)

    official_id = ""
    if selected_product and selected_product.get("prdNo"):
        official_id = str(selected_product.get("prdNo"))
    else:
        official_id = str(choice.raw.get("code", "")) if choice.raw else ""

    st.markdown(
        f"[coway-m 상세 페이지 열기]({detail.source})  | "
        f"[코웨이 공식 상세 보기](https://www.coway.com/product/detail?prdno={official_id})"
    )


if __name__ == "__main__":
    main()
