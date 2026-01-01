import streamlit as st
import requests
from bs4 import BeautifulSoup
import re
import concurrent.futures
import pandas as pd
import time

# ==========================================
# 核心配置 (请确保账号密码正确)
# ==========================================
# 从 Streamlit 的云端配置中读取密码
OXYLABS_USER = st.secrets["OXYLABS_USER"]
OXYLABS_PASS = st.secrets["OXYLABS_PASS"]

# ==========================================
# 爬虫功能函数模块
# ==========================================

def get_store_top_5(seller_id):
    """获取店铺前5个ASIN"""
    url = f"https://www.amazon.com/s?me={seller_id}&s=date-desc-rank"
    payload = {
        'source': 'amazon',
        'url': url,
        'parse': True,
        'render': 'html'
    }
    try:
        response = requests.post(
            'https://realtime.oxylabs.io/v1/queries',
            auth=(OXYLABS_USER, OXYLABS_PASS),
            json=payload,
            timeout=180
        )
        if response.status_code != 200:
            return None, f"列表请求失败: {response.status_code}"

        results = response.json().get('results', [])
        if not results: return [], "未抓取到结果"

        organic_items = results[0].get('content', {}).get('results', {}).get('organic', [])
        products = []
        for item in organic_items:
            asin = item.get('asin')
            title = item.get('title', 'No Title')
            if asin and "Gift Card" not in title:
                products.append({'asin': asin, 'title': title})
                if len(products) >= 5: break

        return products, None
    except Exception as e:
        return None, str(e)


def fetch_details_worker(product_info):
    """并发抓取详情页的工兵函数"""
    asin = product_info['asin']
    title = product_info['title']
    target_url = f'https://www.amazon.com/dp/{asin}'

    payload = {
        'source': 'amazon',
        'url': target_url,
        'parse': False,
        'render': 'html'
    }

    result_data = {
        "ASIN": asin,
        "商品标题": title,
        "上架时间": "未找到",
        "销量排名": "销量0",
        "状态": "成功"
    }

    try:
        response = requests.post(
            'https://realtime.oxylabs.io/v1/queries',
            auth=(OXYLABS_USER, OXYLABS_PASS),
            json=payload,
            timeout=180
        )

        if response.status_code == 200:
            html_content = response.json()['results'][0]['content']
            soup = BeautifulSoup(html_content, 'html.parser')

            # --- 提取上架时间 ---
            date_node = soup.find(string=re.compile("Date First Available"))
            if date_node:
                date_sibling = date_node.parent.find_next_sibling()
                if date_sibling:
                    result_data["上架时间"] = date_sibling.get_text(strip=True)
                else:
                    full_text = date_node.parent.get_text(strip=True)
                    parts = re.split(r"[:\u200e\u200f]+", full_text)
                    if len(parts) > 1: result_data["上架时间"] = parts[-1].strip()

            # --- 提取销量排名 ---
            bsr_node = soup.find(string=re.compile("Best Sellers Rank"))
            if bsr_node:
                bsr_sibling = bsr_node.parent.find_next_sibling()
                if bsr_sibling:
                    raw_bsr = bsr_sibling.get_text(" ", strip=True)
                    # 清理换行，只保留前50个字符
                    clean_bsr = re.sub(r'\s+', ' ', raw_bsr).strip()
                    result_data["销量排名"] = f"🏆 {clean_bsr[:50]}..."
                else:
                    result_data["销量排名"] = "有销量🏆(无详细数据)"
        else:
            result_data["状态"] = f"失败({response.status_code})"

    except Exception:
        result_data["状态"] = "解析异常"

    return result_data


# ==========================================
# 网站界面布局 (UI)
# ==========================================

# 1. 设置页面标题
st.set_page_config(page_title="亚马逊新品监控台", page_icon="🛍️", layout="wide")

st.title("🛍️ 亚马逊店铺新品抓取工具")
st.markdown("输入店铺 ID，自动抓取**最新上架的前 5 个商品**及其详细信息（上架时间、销量排名）。")

# 2. 侧边栏：输入区域
with st.sidebar:
    st.header("🔎 查询设置")
    seller_id_input = st.text_input("请输入店铺 ID (Seller ID)", value="A31KHFIZ2A3LMC")
    st.info("默认 ID 为您之前提供的示例，可随时修改。")
    start_btn = st.button("开始抓取", type="primary", use_container_width=True)

# 3. 主区域：结果展示
if start_btn:
    if not seller_id_input:
        st.error("请先输入店铺 ID！")
    else:
        # --- 第一阶段：获取列表 ---
        status_text = st.empty()  # 占位符，用于动态显示状态
        progress_bar = st.progress(0)

        status_text.info(f"正在扫描店铺 {seller_id_input} 的最新列表...")

        start_time = time.time()
        products, error_msg = get_store_top_5(seller_id_input)

        if error_msg:
            st.error(error_msg)
        elif not products:
            st.warning("该店铺未找到符合条件的新品。")
        else:
            # --- 第二阶段：并发抓取详情 ---
            progress_bar.progress(30)
            status_text.info(f"列表获取成功 (共{len(products)}个)，正在并发抓取详情页...")

            final_data = []

            # 使用并发处理
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
                # 提交任务
                future_to_asin = {executor.submit(fetch_details_worker, p): p for p in products}

                # 实时更新进度条
                completed_count = 0
                for future in concurrent.futures.as_completed(future_to_asin):
                    data = future.result()
                    final_data.append(data)
                    completed_count += 1
                    # 进度条从 30% 走到 100%
                    current_progress = 30 + int((completed_count / len(products)) * 70)
                    progress_bar.progress(current_progress)

            progress_bar.progress(100)
            end_time = time.time()
            duration = end_time - start_time

            # --- 第三阶段：展示结果 ---
            status_text.success(f"✅ 抓取完成！耗时: {duration:.2f} 秒")

            # 转换为 Pandas DataFrame 以表格形式展示
            df = pd.DataFrame(final_data)

            # 调整列顺序
            cols = ["ASIN", "上架时间", "销量排名", "商品标题", "状态"]
            df = df[cols]

            # 展示交互式表格
            st.dataframe(
                df,
                column_config={
                    "商品标题": st.column_config.TextColumn("商品标题", width="medium"),
                    "销量排名": st.column_config.TextColumn("销量排名", width="medium"),
                },
                use_container_width=True,
                hide_index=True
            )

            # --- 第四阶段：下载按钮 ---
            # 生成 CSV 数据
            csv = df.to_csv(index=False).encode('utf-8-sig')  # sig 用于解决中文乱码

            st.download_button(
                label="📥 下载结果为 Excel/CSV",
                data=csv,
                file_name=f"{seller_id_input}_新品数据.csv",
                mime="text/csv",
                type="primary"
            )