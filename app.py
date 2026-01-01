import streamlit as st
import requests
from bs4 import BeautifulSoup
import re
import concurrent.futures
import pandas as pd
import time
import io
from PIL import Image as PILImage
import streamlit.components.v1 as components

# ==========================================
# 1. 核心配置 & 状态初始化
# ==========================================
# 尝试获取密码，如果获取不到直接报错提示，而不是使用硬编码的备用密码
try:
    OXYLABS_USER = st.secrets["OXYLABS_USER"]
    OXYLABS_PASS = st.secrets["OXYLABS_PASS"]
except Exception:
    st.error("❌ 未检测到 Secrets 配置！")
    st.info("如果是本地运行，请在 .streamlit/secrets.toml 中配置账号密码。")
    st.info("如果是云端部署，请在后台 Settings -> Secrets 中配置。")
    st.stop() # 强制停止运行，防止报错

# --- 初始化 Session State (用于持久化数据，解决点击下载刷新问题) ---
if 'data_result' not in st.session_state:
    st.session_state.data_result = None  # 存储最终 DataFrame
if 'all_asins' not in st.session_state:
    st.session_state.all_asins = []  # 存储所有 ASIN 列表
if 'execution_logs' not in st.session_state:
    st.session_state.execution_logs = []
if 'excel_data' not in st.session_state:
    st.session_state.excel_data = None  # 缓存生成的 Excel


# --- 回调函数：用于清空输入框 ---
def clear_state(key):
    st.session_state[key] = ""


# ==========================================
# 2. 网络请求核心
# ==========================================
def make_request_with_audit(payload, task_type, task_id):
    url = "https://realtime.oxylabs.io/v1/queries"

    if task_type == "店铺查询":
        TIMEOUT_SEC = 45
        MAX_RETRIES = 2
    else:
        TIMEOUT_SEC = 20
        MAX_RETRIES = 3

    local_logs = []

    for attempt in range(MAX_RETRIES + 1):
        cur_start = time.time()
        try:
            response = requests.post(
                url,
                auth=(OXYLABS_USER, OXYLABS_PASS),
                json=payload,
                timeout=TIMEOUT_SEC
            )
            duration = time.time() - cur_start

            log_entry = {
                "任务类型": task_type,
                "目标ID": task_id,
                "耗时(秒)": round(duration, 2),
                "状态码": response.status_code,
                "重试轮次": attempt
            }
            local_logs.append(log_entry)

            if response.status_code == 200:
                return response, local_logs
            if response.status_code in [429, 500, 502, 503, 504]:
                time.sleep(1)
                continue
            return response, local_logs

        except Exception as e:
            duration = time.time() - cur_start
            local_logs.append({
                "任务类型": task_type,
                "目标ID": task_id,
                "耗时(秒)": round(duration, 2),
                "状态码": "超时/Err",
                "重试轮次": attempt
            })
            continue

    return None, local_logs


# ==========================================
# 3. 业务逻辑
# ==========================================

def get_store_top_5(seller_id):
    url = f"https://www.amazon.com/s?me={seller_id}&s=date-desc-rank"
    payload = {'source': 'amazon', 'url': url, 'parse': True, 'render': 'html'}

    found_products = []
    response, logs = make_request_with_audit(payload, "店铺查询", seller_id)

    if not response or response.status_code != 200:
        return [], "请求失败", logs

    try:
        results = response.json().get('results', [])
        if not results: return [], "无数据", logs

        organic_items = results[0].get('content', {}).get('results', {}).get('organic', [])

        for item in organic_items:
            asin = item.get('asin')
            title = item.get('title', 'No Title')
            if asin and "Gift Card" not in title:
                found_products.append({'店铺ID': seller_id, 'ASIN': asin, '商品标题': title})
                if len(found_products) >= 5: break
        return found_products, None, logs
    except Exception as e:
        return [], str(e), logs


def fetch_details_worker(product_info):
    asin = product_info['ASIN']
    target_url = f'https://www.amazon.com/dp/{asin}'
    payload = {'source': 'amazon', 'url': target_url, 'parse': False, 'render': 'html'}

    result_data = product_info.copy()
    result_data.update({
        "主图": "",
        "上架时间": "未找到",
        "销量排名": "销量0",
        "状态": "成功"
    })

    response, logs = make_request_with_audit(payload, "商品详情", asin)

    if response and response.status_code == 200:
        try:
            html_content = response.json()['results'][0]['content']
            soup = BeautifulSoup(html_content, 'html.parser')

            img_tag = soup.find('img', {'id': 'landingImage'})
            if img_tag:
                img_url = img_tag.get('data-old-hires')
                if not img_url:
                    img_url = img_tag.get('src')
                if img_url:
                    result_data["主图"] = img_url.strip()

            date_node = soup.find(string=re.compile("Date First Available"))
            if date_node:
                date_sibling = date_node.parent.find_next_sibling()
                if date_sibling:
                    result_data["上架时间"] = date_sibling.get_text(strip=True)
                else:
                    full_text = date_node.parent.get_text(strip=True)
                    parts = re.split(r"[:\u200e\u200f]+", full_text)
                    if len(parts) > 1: result_data["上架时间"] = parts[-1].strip()

            bsr_node = soup.find(string=re.compile("Best Sellers Rank"))
            if bsr_node:
                bsr_sibling = bsr_node.parent.find_next_sibling()
                if bsr_sibling:
                    raw_bsr = bsr_sibling.get_text(" ", strip=True)
                    clean_bsr = re.sub(r'\s+', ' ', raw_bsr).strip()
                    result_data["销量排名"] = f"🏆 {clean_bsr[:50]}..."
                else:
                    result_data["销量排名"] = "有销量🏆(无详细数据)"
        except Exception:
            result_data["状态"] = "解析异常"
    else:
        code = response.status_code if response else "TimeOut"
        result_data["状态"] = f"失败({code})"

    return result_data, logs


# ==========================================
# 4. 极速流处理器
# ==========================================
def process_stream_fast(items, worker_func, progress_bar, status_text_element, stage_name, start_percent, end_percent):
    total_items = len(items)
    futures = []
    results = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as executor:
        for i, item in enumerate(items):
            futures.append(executor.submit(worker_func, item))
            time.sleep(0.25)

            current_count = i + 1
            status_text_element.text(f"🚀 {stage_name}：发起请求 {current_count}/{total_items} ...")
            pre_progress = start_percent + int((current_count / total_items) * (end_percent - start_percent) * 0.5)
            progress_bar.progress(pre_progress)

        completed_count = 0
        for i, future in enumerate(concurrent.futures.as_completed(futures)):
            completed_count += 1
            return_val = future.result()

            if len(return_val) == 2:
                data, logs = return_val
                results.append(data)
            elif len(return_val) == 3:
                products, err, logs = return_val
                results.append((products, err))

            if logs:
                st.session_state.execution_logs.extend(logs)

            status_text_element.text(f"📥 {stage_name}：处理数据 {completed_count}/{total_items}")
            current_progress = start_percent + int((completed_count / total_items) * (end_percent - start_percent))
            progress_bar.progress(current_progress)

    return results


# ==========================================
# 5. Excel 生成器
# ==========================================
def generate_excel_with_images(df):
    output = io.BytesIO()
    # 按照要求的顺序排列
    cols_order = ["主图", "商品标题", "上架时间", "销量排名", "ASIN", "店铺ID", "状态"]
    final_cols = [c for c in cols_order if c in df.columns]
    df_export = df[final_cols].copy()

    with pd.ExcelWriter(output, engine='xlsxwriter') as writer:
        df_export.to_excel(writer, index=False, sheet_name='Sheet1')
        workbook = writer.book
        worksheet = writer.sheets['Sheet1']

        # 列宽设置
        worksheet.set_column('A:A', 12)  # 主图
        worksheet.set_column('B:B', 40)  # 标题
        worksheet.set_column('C:G', 20)  # 其他
        worksheet.set_default_row(60)  # 行高 60 (适应 70px)

        header_format = workbook.add_format(
            {'bold': True, 'align': 'center', 'valign': 'vcenter', 'bg_color': '#D7E4BC'})
        worksheet.set_row(0, 30, header_format)

        img_col_idx = 0

        for idx, row in df_export.iterrows():
            img_url = row.get('主图', '')
            row_num = idx + 1

            if img_url and str(img_url).startswith('http'):
                try:
                    img_data = requests.get(img_url, timeout=5).content
                    image = PILImage.open(io.BytesIO(img_data))
                    image.thumbnail((70, 70))  # 尺寸减半
                    img_byte_arr = io.BytesIO()
                    image.save(img_byte_arr, format=image.format)

                    worksheet.insert_image(
                        row_num,
                        img_col_idx,
                        img_url,
                        {'image_data': img_byte_arr, 'x_scale': 1, 'y_scale': 1, 'object_position': 2}
                    )
                except Exception:
                    worksheet.write(row_num, img_col_idx, "Err")
            else:
                worksheet.write(row_num, img_col_idx, "No Img")

    return output.getvalue()


# ==========================================
# 6. 网站 UI (v5.2 布局优化)
# ==========================================

st.set_page_config(page_title="亚马逊监控台 v5.2", page_icon="📸", layout="wide")

st.title("📸 亚马逊新品抓取 (v5.2 持久版)")

with st.sidebar:
    # --- 1. 店铺设置 (垂直底部对齐) ---
    c1, c2 = st.columns([8, 2], vertical_alignment="bottom")
    with c1:
        st.subheader("1. 监控店铺ID")
    with c2:
        st.button("🗑️", key="btn_cls_s", help="清空店铺列表", on_click=clear_state, args=("sellers",))

    seller_ids_text = st.text_area("店铺ID列表", height=150, placeholder="A31KHFIZ2A3LMC\n...", key="sellers",
                                   label_visibility="collapsed")
    seller_ids = [line.strip() for line in seller_ids_text.split('\n') if line.strip()]

    # --- 2. 排除设置 (垂直底部对齐) ---
    st.divider()
    c3, c4 = st.columns([8, 2], vertical_alignment="bottom")
    with c3:
        st.subheader("2. 排除Asin列表")
    with c4:
        st.button("🗑️", key="btn_cls_e", help="清空ASIN列表", on_click=clear_state, args=("exclude",))

    exclude_text = st.text_area("排除ASIN列表", height=150, placeholder="B0GD7TVWMT\n...", key="exclude",
                                label_visibility="collapsed")
    exclude_set = set([line.strip() for line in exclude_text.split('\n') if line.strip()])

    # --- 逻辑控制 ---
    allow_start = False

    if len(seller_ids) > 40:
        st.error(f"⚠️ 店铺超限 ({len(seller_ids)}/40)")
    elif not seller_ids:
        st.info("请先输入店铺 ID")
    else:
        if not exclude_set:
            st.warning("⚠️ 未填写排除项")
            agree = st.checkbox("强制全量抓取 (已知晓费用)")
            if agree: allow_start = True
        else:
            allow_start = True
            st.success(f"✅ 已启用增量 (排除 {len(exclude_set)} 个)")

    st.divider()
    start_btn = st.button("🔥 启动抓取", type="primary", use_container_width=True, disabled=not allow_start)

# ==========================================
# 7. 主执行逻辑
# ==========================================

# 只有点击按钮时，才进行抓取运算
if start_btn and seller_ids:
    # 清除旧数据
    st.session_state.execution_logs = []
    st.session_state.data_result = None
    st.session_state.excel_data = None
    st.session_state.all_asins = []

    total_start_time = time.time()

    # UI 占位
    status_container = st.container()
    status_text = status_container.empty()
    progress_bar = status_container.progress(0)

    # --- Phase 1: 店铺扫描 ---
    raw_store_results = process_stream_fast(
        items=seller_ids,
        worker_func=get_store_top_5,
        progress_bar=progress_bar,
        status_text_element=status_text,
        stage_name="查询店铺",
        start_percent=0,
        end_percent=40
    )

    all_found_products = []
    for res in raw_store_results:
        products, err = res
        if not err: all_found_products.extend(products)

    # 保存所有ASIN到session
    st.session_state.all_asins = [p['ASIN'] for p in all_found_products]

    status_text.text("📊 店铺最新上架 ASIN 统计完成...")

    # --- 增量过滤 ---
    total_found = len(all_found_products)
    final_tasks = []
    skipped_count = 0

    for item in all_found_products:
        if item['ASIN'] in exclude_set:
            skipped_count += 1
        else:
            final_tasks.append(item)

    status_text.text(f"🛡️ 排除 ASIN 完成 (剩余 {len(final_tasks)} 个)")
    time.sleep(0.5)

    # --- Phase 2: 详情抓取 ---
    if final_tasks:
        final_results = process_stream_fast(
            items=final_tasks,
            worker_func=fetch_details_worker,
            progress_bar=progress_bar,
            status_text_element=status_text,
            stage_name="查询商品数据",
            start_percent=40,
            end_percent=95
        )

        status_text.text(f"⚙️ 正在处理最终数据...")
        progress_bar.progress(98)

        # 存入 Session State
        st.session_state.data_result = pd.DataFrame(final_results)

        total_time = time.time() - total_start_time
        status_text.success(f"✅ 任务完成！总耗时: {total_time:.2f} 秒")
        progress_bar.progress(100)

    elif total_found > 0:
        progress_bar.progress(100)
        status_text.success("✅ 所有商品均已排除，无新任务。")
        st.session_state.data_result = pd.DataFrame()  # 空表防止报错
    else:
        st.error("未找到任何商品。")
        st.session_state.data_result = pd.DataFrame()

# ==========================================
# 8. 结果渲染逻辑 (持久化展示)
# ==========================================

if st.session_state.data_result is not None:
    # 1. 顶部：ASIN 列表 (含一键复制)
    st.divider()

    # 构建 ASIN 字符串
    asin_text = "\n".join(st.session_state.all_asins)

    # 布局：左侧标题，右侧绿色按钮
    col_a, col_b = st.columns([8, 2], vertical_alignment="bottom")
    with col_a:
        st.caption(f"📋 本次扫描到的所有 ASIN (共 {len(st.session_state.all_asins)} 个)")
    with col_b:
        # 🟢 绿色五角星复制按钮 (JS注入 - 带反馈动画版)
        # 注意：这里增加了 .replace('\n', '\\n') 确保多行文本能被 JS 正确读取
        js_asin_text = asin_text.replace('\n', '\\n')

        components.html(
            f"""
            <html>
                <head>
                    <meta charset="UTF-8">
                    <style>
                        body {{ margin: 0; padding: 0; }}
                        .copy-btn {{
                            background-color: #28a745; 
                            color: white; 
                            border: none; 
                            border-radius: 5px; 
                            padding: 6px 12px; 
                            cursor: pointer;
                            font-family: "Source Sans Pro", sans-serif;
                            font-weight: bold;
                            width: 100%;
                            height: 40px;
                            transition: all 0.3s ease;
                            display: flex;
                            align-items: center;
                            justify-content: center;
                            font-size: 14px;
                        }}
                        .copy-btn:hover {{
                            background-color: #218838;
                            box-shadow: 0 2px 4px rgba(0,0,0,0.2);
                        }}
                        .copy-btn:active {{
                            transform: translateY(1px);
                        }}
                        .success {{
                            background-color: #1e7e34 !important;
                        }}
                    </style>
                </head>
                <body>
                    <script>
                    function copyToClipboard() {{
                        const text = `{js_asin_text}`;
                        const btn = document.getElementById("copyBtn");

                        function showSuccess() {{
                            const originalText = btn.innerText;
                            btn.innerText = "✅ 复制成功!";
                            btn.classList.add("success");

                            setTimeout(function() {{
                                btn.innerText = originalText;
                                btn.classList.remove("success");
                            }}, 2000);
                        }}

                        // 优先使用新版 API
                        if (navigator.clipboard && window.isSecureContext) {{
                            navigator.clipboard.writeText(text)
                                .then(showSuccess)
                                .catch(err => {{
                                    console.error('Async Copy Error:', err);
                                    fallbackCopy(text); // 失败尝试降级方案
                                }});
                        }} else {{
                            fallbackCopy(text);
                        }}

                        // 降级兼容方案 (老式浏览器/非HTTPS环境)
                        function fallbackCopy(text) {{
                            let textArea = document.createElement("textarea");
                            textArea.value = text;
                            textArea.style.position = "fixed";
                            textArea.style.left = "-9999px";
                            document.body.appendChild(textArea);
                            textArea.select();
                            try {{
                                document.execCommand('copy');
                                showSuccess();
                            }} catch (err) {{
                                console.error('Fallback Copy Error:', err);
                                btn.innerText = "❌ 复制失败";
                                setTimeout(() => btn.innerText = "★ 一键复制", 2000);
                            }}
                            document.body.removeChild(textArea);
                        }}
                    }}
                    </script>
                    <button id="copyBtn" class="copy-btn" onclick="copyToClipboard()">
                        ★ 一键复制
                    </button>
                </body>
            </html>
            """,
            height=45  # 稍微调高一点高度防止边缘被切
        )

    # 限制高度的文本框 (height=100 约显示 3-4 行)
    st.text_area("asin_list_display", value=asin_text, height=100, label_visibility="collapsed")

    # 2. 中间：数据表格
    df = st.session_state.data_result
    if not df.empty:
        # 按要求排序: 主图-商品标题-上架时间-销量排名-ASIN-店铺ID-状态
        cols_order = ["主图", "商品标题", "上架时间", "销量排名", "ASIN", "店铺ID", "状态"]
        valid_cols = [c for c in cols_order if c in df.columns]
        df_sorted = df.sort_values(by="店铺ID")[valid_cols]

        st.subheader("🖼️ 结果预览")
        st.dataframe(
            df_sorted,
            column_config={
                "主图": st.column_config.ImageColumn("主图", width="small"),
                "商品标题": st.column_config.TextColumn("商品标题", width="medium"),
            },
            use_container_width=True,
            hide_index=True
        )

        # 3. 底部：下载按钮
        st.write("")

        # 缓存 Excel 生成，避免重复生成
        if st.session_state.excel_data is None:
            with st.spinner("🖼️ 正在生成 Excel (包含压缩图片)..."):
                st.session_state.excel_data = generate_excel_with_images(df_sorted)

        st.download_button(
            label="📥 下载带图 Excel 表格",
            data=st.session_state.excel_data,
            file_name=f"Amazon_Images_{time.strftime('%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary",
            use_container_width=True
        )

    # 4. 最底部：日志
    with st.expander("⏱️ 性能日志"):
        log_df = pd.DataFrame(st.session_state.execution_logs)
        if not log_df.empty:
            st.dataframe(log_df, use_container_width=True)
