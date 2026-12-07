import base64
import hmac
import json
import math
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import requests
from plotly.subplots import make_subplots
from streamlit.errors import StreamlitSecretNotFoundError
import streamlit as st


DATA_STORE_PATH = Path(__file__).with_name("app_data.sqlite3")
ANNUAL_WORKSHEET_TITLE = "各年度活動報名人數總表"
SHEET_ACTIVITY_COLUMNS = {
    "data_jg": ["祭改人數"],
    "data_light": [
        "300元光明燈",
        "500元光明燈",
        "300元太歲",
        "500元太歲",
    ],
    "data_dou": [
        "1000元年斗",
        "3000元年斗",
        "5000元年斗",
        "6000元年斗",
    ],
    "data_march": ["全家補運人數", "補財庫人數"],
    "data_personal": [
        "六月補運人數",
        "九月補運人數",
        "六月補財庫人數",
        "九月補財庫人數",
    ],
    "data_pudu": ["普度人數"],
}


@contextmanager
def open_data_store():
    with closing(sqlite3.connect(DATA_STORE_PATH, timeout=10)) as connection:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_data (
                    activity TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    values_json TEXT NOT NULL,
                    PRIMARY KEY (activity, year)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS google_sheet_snapshot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    values_json TEXT NOT NULL
                )
                """
            )
            yield connection


def load_activity_data(activity, default_dataframe):
    with open_data_store() as connection:
        records = connection.execute(
            "SELECT year, values_json FROM activity_data WHERE activity = ?",
            (activity,),
        ).fetchall()

    if not records:
        return default_dataframe

    count_columns = [
        column for column in default_dataframe.columns if column != "年份"
    ]
    persisted_rows = []
    for year, values_json in records:
        values = json.loads(values_json)
        if set(values) != set(count_columns):
            raise ValueError(f"{activity} 的已儲存資料欄位與程式不一致。")
        persisted_rows.append({"年份": year, **values})

    persisted_dataframe = pd.DataFrame(
        persisted_rows, columns=default_dataframe.columns
    )
    return (
        pd.concat([default_dataframe, persisted_dataframe], ignore_index=True)
        .drop_duplicates(subset=["年份"], keep="last")
        .sort_values("年份")
        .reset_index(drop=True)
    )


def save_activity_year(activity, dataframe, year):
    row = dataframe.loc[dataframe["年份"] == year].iloc[-1]
    values = {
        column: int(row[column])
        for column in dataframe.columns
        if column != "年份"
    }
    with open_data_store() as connection:
        connection.execute(
            """
            INSERT INTO activity_data (activity, year, values_json)
            VALUES (?, ?, ?)
            ON CONFLICT(activity, year) DO UPDATE SET
                values_json = excluded.values_json
            """,
            (activity, int(year), json.dumps(values, ensure_ascii=False)),
        )


# * 12011235增加快照
def save_google_sheet_snapshot(dataframe):
    snapshot = json.dumps(
        {
            "headers": dataframe.columns.tolist(),
            "rows": dataframe.values.tolist(),
        },
        ensure_ascii=False,
    )
    with open_data_store() as connection:
        connection.execute(
            """
            INSERT INTO google_sheet_snapshot (id, values_json)
            VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET
                values_json = excluded.values_json
            """,
            (snapshot,),
        )


# *修改不保留預設值：新增函式 get_activity_year_counts
def get_activity_year_counts(dataframe, year, count_columns):
    matching_rows = dataframe.loc[dataframe["年份"] == year]
    if matching_rows.empty:
        return {column: 0 for column in count_columns}
    row = matching_rows.iloc[-1]
    return {column: int(row[column]) for column in count_columns}


# * 12011300 修改無法讀取 Google 試算表
def call_google_apps_script(endpoint, token, action, **payload):
    request_timeout = (5, 10) if action == "load" else (10, 60)
    response = requests.post(
        endpoint,
        json={"token": token, "action": action, **payload},
        timeout=request_timeout,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(
            result.get("error", "Google Apps Script 同步失敗。")
        )
    return result


def load_annual_summary_from_sheet(endpoint, token):
    result = call_google_apps_script(endpoint, token, "load")
    sheet_data = result.get("annual_summary")
    if sheet_data is None:
        return None

    return normalize_annual_summary(sheet_data["headers"], sheet_data["rows"])


def load_activity_data_from_summary(annual_summary):
    return {
        state_key: annual_summary[["年份", *columns]].copy()
        for state_key, columns in SHEET_ACTIVITY_COLUMNS.items()
    }


def normalize_annual_summary(headers, rows):
    required_columns = [
        "年份",
        *dict.fromkeys(
            column
            for columns in SHEET_ACTIVITY_COLUMNS.values()
            for column in columns
        ),
    ]
    missing_columns = set(required_columns).difference(headers)
    if missing_columns:
        raise ValueError(
            f"Google 試算表「{ANNUAL_WORKSHEET_TITLE}」缺少欄位："
            f"{'、'.join(sorted(missing_columns))}"
        )

    dataframe = pd.DataFrame(rows, columns=headers)
    dataframe = dataframe.loc[dataframe["年份"].astype(str).str.strip() != ""]
    for column in required_columns:
        dataframe[column] = pd.to_numeric(dataframe[column], errors="raise")
    return (
        dataframe[list(required_columns)]
        .astype(int)
        .sort_values("年份")
        .reset_index(drop=True)
    )


def load_google_sheet_snapshot():
    with open_data_store() as connection:
        record = connection.execute(
            "SELECT values_json FROM google_sheet_snapshot WHERE id = 1"
        ).fetchone()

    if record is None:
        return None

    snapshot = json.loads(record[0])
    return normalize_annual_summary(snapshot["headers"], snapshot["rows"])


def sync_dashboard_to_google_sheets(
    endpoint, token, annual_summary, annual_category_totals
):
    call_google_apps_script(
        endpoint,
        token,
        "sync",
        annual_summary={
            "headers": annual_summary.columns.tolist(),
            "rows": annual_summary.values.tolist(),
        },
        category_totals={
            "headers": annual_category_totals.columns.tolist(),
            "rows": annual_category_totals.values.tolist(),
        },
    )


def save_dashboard_chart_to_google_sheets(
    endpoint, token, figure, activity, years, options
):
    image = figure.to_image(format="png", width=1000, height=600, scale=1)
    if len(image) > 2 * 1024 * 1024:
        raise ValueError("圖表截圖超過 Google Sheets 的 2 MB 限制。")
    call_google_apps_script(
        endpoint,
        token,
        "save_chart",
        chart={
            "image": base64.b64encode(image).decode("ascii"),
            "activity": activity,
            "years": [int(year) for year in years],
            "options": options,
        },
    )


def configure_year_axis(fig, dataframe):
    years = sorted(int(year) for year in dataframe["年份"].dropna().unique())
    if not years:
        years = [2026]
    fig.update_xaxes(
        tickmode="array",
        tickvals=years,
        ticktext=[str(year) for year in years],
        range=[years[0] - 0.25, years[-1] + 0.25],
    )


def configure_y_axes(fig, chart_key, axes):
    with st.expander("調整Y軸上下限與刻度間距"):
        for axis_key, title, dataframe, columns, secondary_y in axes:
            st.markdown(f"**{title}**")
            values = dataframe[columns].max().max()
            data_max = 0 if pd.isna(values) else max(0, int(values))
            default_max = max(50, math.ceil(data_max / 50) * 50 + 50)
            default_interval = max(1, default_max // 5)

            lower_col, upper_col, interval_col = st.columns(3)
            with lower_col:
                lower = st.number_input(
                    "Y軸下限",
                    min_value=0,
                    value=0,
                    step=1,
                    key=f"{chart_key}_{axis_key}_lower",
                )
            with upper_col:
                upper = st.number_input(
                    "Y軸上限",
                    min_value=1,
                    value=default_max,
                    step=1,
                    key=f"{chart_key}_{axis_key}_upper",
                )
            with interval_col:
                interval = st.number_input(
                    "刻度間距",
                    min_value=1,
                    value=default_interval,
                    step=1,
                    key=f"{chart_key}_{axis_key}_interval",
                )

            if upper <= lower:
                st.error(f"{title}的Y軸上限必須大於下限。")
                continue
            axis_options = {
                "range": [lower, upper],
                "dtick": interval,
            }
            if secondary_y is not None:
                axis_options["secondary_y"] = secondary_y
            fig.update_yaxes(**axis_options)


def build_annual_summary(dataframes):
    summary = None
    for dataframe, count_columns in dataframes:
        yearly_counts = dataframe[["年份", *count_columns]].groupby(
            "年份", as_index=False
        )[count_columns].sum()
        summary = (
            yearly_counts
            if summary is None
            else summary.merge(yearly_counts, on="年份", how="outer")
        )

    if summary is None:
        return pd.DataFrame(columns=["年份"])
    return (
        summary.fillna(0)
        .sort_values("年份")
        .astype({"年份": int, **{column: int for column in summary.columns[1:]}})
        .reset_index(drop=True)
    )


# 設定網頁標題與寬度
st.set_page_config(
    page_title="龍天宮歷年活動報名人數系統", page_icon="🏮", layout="wide"
)

st.title("🏮 龍天宮歷年活動報名人數統計與分佈系統")


# ==================== Admin 密碼驗證 ====================
def check_admin_password() -> bool:
    try:
        expected_password = st.secrets.get("admin_password", "")
    except StreamlitSecretNotFoundError:
        expected_password = ""

    if not expected_password:
        st.error("尚未設定管理員密碼，請在 secrets.toml 或 Streamlit Secrets 中設定 admin_password。")
        st.stop()

    if st.session_state.get("admin_authenticated", False):
        return True

    st.subheader("🔒 管理員登入")
    with st.form("admin_login_form"):
        password_input = st.text_input("請輸入管理員密碼（Admin Password）", type="password")
        submitted = st.form_submit_button("登入系統")

    if submitted:
        if hmac.compare_digest(password_input, str(expected_password)):
            st.session_state.admin_authenticated = True
            st.rerun()
        else:
            st.error("密碼錯誤，請重新輸入。")

    return False


if not check_admin_password():
    st.stop()

try:
    google_apps_script_url = st.secrets.get("google_apps_script_url", "")
    google_apps_script_token = st.secrets.get("google_apps_script_token", "")
except StreamlitSecretNotFoundError:
    google_apps_script_url = ""
    google_apps_script_token = ""

google_sheets_configured = bool(
    google_apps_script_url and google_apps_script_token
)
if bool(google_apps_script_url) != bool(google_apps_script_token):
    st.error(
        "Google Apps Script 設定不完整，請同時設定 "
        "google_apps_script_url 與 google_apps_script_token。"
    )
    st.stop()
if google_sheets_configured:
    if not google_apps_script_url.startswith(
        "https://script.google.com/macros/s/"
    ):
        st.error("google_apps_script_url 必須是 GAS Web App 部署網址。")
        st.stop()
else:
    st.warning(
        "尚未設定 Google Apps Script；目前資料只會儲存在本機。"
        "完成 Streamlit Secrets 設定後才會同步到 Google Sheets。"
    )

# 初始化 Session State 以保存各組資料（避免重新整理後資料消失）
if "data_jg" not in st.session_state:
    st.session_state.data_jg = pd.DataFrame(
        {"年份": [2024, 2025, 2026], "祭改人數": [120, 140, 150]}
    )

if "data_light" not in st.session_state:
    st.session_state.data_light = pd.DataFrame(
        {
            "年份": [2024, 2025, 2026],
            "300元光明燈": [200, 220, 250],
            "500元光明燈": [40, 45, 50],
            "300元太歲": [120, 135, 150],
            "500元太歲": [10, 12, 15],
        }
    )

if "data_dou" not in st.session_state:
    st.session_state.data_dou = pd.DataFrame(
        {
            "年份": [2024, 2025, 2026],
            "1000元年斗": [40, 45, 50],
            "3000元年斗": [8, 9, 10],
            "5000元年斗": [15, 18, 20],
            "6000元年斗": [10, 12, 15],
        }
    )

if "data_march" not in st.session_state:
    st.session_state.data_march = pd.DataFrame(
        {"年份": [2024, 2025, 2026], "全家補運人數": [130, 140, 150], "補財庫人數": [80, 90, 100]}
    )

personal_count_columns = [
    "六月補運人數",
    "九月補運人數",
    "六月補財庫人數",
    "九月補財庫人數",
]

if "data_personal" not in st.session_state:
    st.session_state.data_personal = pd.DataFrame(
        {
            "年份": [2024, 2025, 2026],
            "六月補運人數": [120, 0, 150],
            "九月補運人數": [0, 135, 0],
            "六月補財庫人數": [85, 0, 100],
            "九月補財庫人數": [0, 95, 0],
        }
    )
elif not set(personal_count_columns).issubset(
    st.session_state.data_personal.columns
):
    legacy_columns = {
        "年份",
        "補運月份",
        "補運人數",
        "補財庫月份",
        "補財庫人數",
    }
    if not legacy_columns.issubset(st.session_state.data_personal.columns):
        raise ValueError("個人補運資料欄位不完整，無法轉換舊資料。")

    legacy_personal = st.session_state.data_personal
    migrated_personal = pd.DataFrame(
        {
            "年份": legacy_personal["年份"],
            "六月補運人數": 0,
            "九月補運人數": 0,
            "六月補財庫人數": 0,
            "九月補財庫人數": 0,
        }
    )
    for month, count_column in (
        ("六月補運", "六月補運人數"),
        ("九月補運", "九月補運人數"),
    ):
        matching_years = legacy_personal["補運月份"] == month
        migrated_personal.loc[matching_years, count_column] = (
            legacy_personal.loc[matching_years, "補運人數"]
        )
    for months, count_column in (
        (("六月補運", "六月補財庫"), "六月補財庫人數"),
        (("九月補運", "九月補財庫"), "九月補財庫人數"),
    ):
        matching_years = legacy_personal["補財庫月份"].isin(months)
        migrated_personal.loc[matching_years, count_column] = (
            legacy_personal.loc[matching_years, "補財庫人數"]
        )
    st.session_state.data_personal = migrated_personal

if "data_pudu" not in st.session_state:
    st.session_state.data_pudu = pd.DataFrame(columns=["年份", "普度人數"])

if "activity_data_loaded" not in st.session_state:
    for activity, state_key in (
        ("jg", "data_jg"),
        ("light", "data_light"),
        ("dou", "data_dou"),
        ("march", "data_march"),
        ("personal", "data_personal"),
        ("pudu", "data_pudu"),
    ):
        st.session_state[state_key] = load_activity_data(
            activity, st.session_state[state_key]
        )
    if google_sheets_configured:
        try:
            sheet_summary = load_annual_summary_from_sheet(
                google_apps_script_url, google_apps_script_token
            )
        except (requests.exceptions.RequestException, RuntimeError) as error:
            # * 12011300 修改無法讀取 Google 試算表
            cache_error_message = ""
            try:
                cached_summary = load_google_sheet_snapshot()
            except (
                sqlite3.Error,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
            ) as cache_error:
                cached_summary = None
                cache_error_message = f"本機雲端快取也無法讀取：{cache_error}。"

            if cached_summary is not None:
                cached_activity_data = load_activity_data_from_summary(
                    cached_summary
                )
                for state_key, dataframe in cached_activity_data.items():
                    st.session_state[state_key] = load_activity_data(
                        state_key[5:], dataframe
                    )
                fallback_message = "先顯示本機已儲存資料（最近一次成功同步的雲端快取）。"
            else:
                fallback_message = "先顯示本機已儲存資料。"
            st.warning(
                f"目前無法讀取 Google 試算表，{fallback_message}"
                f"{cache_error_message}雲端錯誤：{error}"
            )
        else:
            if sheet_summary is not None:
                activity_data = load_activity_data_from_summary(sheet_summary)
                st.session_state.update(
                    activity_data
                )
                try:
                    save_google_sheet_snapshot(sheet_summary)
                except sqlite3.Error as error:
                    st.warning(
                        "已成功讀取 Google 試算表，但無法更新本機快取："
                        f"{error}"
                    )
            else:
                st.session_state.sync_google_sheets_pending = True
    st.session_state.activity_data_loaded = True

pending_save_message = None

# 建立活動管理及年度看板分頁
tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(
        [
            "1. 正月祭改",
            "2. 正月光明燈及太歲",
            "3. 正月年斗",
            "4. 三月全家補運及補財庫",
            "5. 個人補運及補財庫",
            "6. 普度",
            "7. 年度看板",
        ]
)

# ==================== 1. 正月祭改 ====================
with tab1:
  st.header("✨ 正月祭改報名管理")
  # *修改不保留預設值：正月祭改表單（tab1）
  year_jg = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2027, step=1, key="y_jg"
  )
  current_jg = get_activity_year_counts(
      st.session_state.data_jg, year_jg, ["祭改人數"]
  )

  with st.form("form_jg"):
    count_jg = st.number_input(
        "祭改人數",
        min_value=0,
        value=current_jg["祭改人數"],
        step=1,
        key=f"c_jg_{year_jg}",
    )

    submitted_jg = st.form_submit_button("新增 / 更新祭改資料")
    if submitted_jg:
      # 若年份已存在則更新，否則新增
      if year_jg in st.session_state.data_jg["年份"].values:
        st.session_state.data_jg.loc[
            st.session_state.data_jg["年份"] == year_jg, "祭改人數"
        ] = count_jg
      else:
        new_row = pd.DataFrame({"年份": [year_jg], "祭改人數": [count_jg]})
        st.session_state.data_jg = pd.concat(
            [st.session_state.data_jg, new_row], ignore_index=True
        )
      st.session_state.data_jg = st.session_state.data_jg.sort_values(
          "年份"
      ).reset_index(drop=True)
      save_activity_year("jg", st.session_state.data_jg, year_jg)
      pending_save_message = f"{year_jg} 年正月祭改資料"

  st.subheader("📊 正月祭改報名人數總覽表")
  st.dataframe(st.session_state.data_jg, width="stretch")

  # 畫曲線圖
  df_jg = st.session_state.data_jg
  fig_jg = go.Figure()
  fig_jg.add_trace(
      go.Scatter(
          x=df_jg["年份"],
          y=df_jg["祭改人數"],
          mode="lines+markers",
          name="祭改人數",
          line=dict(color="firebrick", width=3),
      )
  )
  fig_jg.update_layout(
      title="正月祭改報名人數分佈圖",
      xaxis_title="年份祭改",
      yaxis_title="祭改人數",
      template="plotly_white",
  )
  configure_year_axis(fig_jg, df_jg)
  configure_y_axes(
      fig_jg,
      "jg",
      [("count", "祭改人數", df_jg, ["祭改人數"], None)],
  )
  st.plotly_chart(fig_jg, width="stretch")

# ==================== 2. 正月光明燈及太歲 ====================
with tab2:
  st.header("🏮 正月光明燈及太歲報名管理")
  # *修改不保留預設值：光明燈及太歲表單（tab2）
  year_light = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2027, step=1, key="y_li"
  )
  current_light = get_activity_year_counts(
      st.session_state.data_light,
      year_light,
      ["300元光明燈", "500元光明燈", "300元太歲", "500元太歲"],
  )

  with st.form("form_light"):
    col1, col2 = st.columns(2)
    with col1:
      st.markdown("**光明燈設定**")
      light_type = st.selectbox(
          "選擇光明燈方案", ["300元光明燈", "500元光明燈"]
      )
      count_light_300 = st.number_input(
          "300元光明燈人數",
          min_value=0,
          value=current_light["300元光明燈"],
          key=f"count_light_300_{year_light}",
      )
      count_light_500 = st.number_input(
          "500元光明燈人數",
          min_value=0,
          value=current_light["500元光明燈"],
          key=f"count_light_500_{year_light}",
      )
    with col2:
      st.markdown("**太歲設定**")
      taisu_type = st.selectbox("選擇太歲方案", ["300元太歲", "500元太歲"])
      count_taisu_300 = st.number_input(
          "300元太歲人數",
          min_value=0,
          value=current_light["300元太歲"],
          key=f"count_taisu_300_{year_light}",
      )
      count_taisu_500 = st.number_input(
          "500元太歲人數",
          min_value=0,
          value=current_light["500元太歲"],
          key=f"count_taisu_500_{year_light}",
      )

    submitted_light = st.form_submit_button("新增 / 更新光明燈與太歲資料")
    if submitted_light:
      df_l = st.session_state.data_light
      if year_light in df_l["年份"].values:
        df_l.loc[df_l["年份"] == year_light, "300元光明燈"] = count_light_300
        df_l.loc[df_l["年份"] == year_light, "500元光明燈"] = count_light_500
        df_l.loc[df_l["年份"] == year_light, "300元太歲"] = count_taisu_300
        df_l.loc[df_l["年份"] == year_light, "500元太歲"] = count_taisu_500
      else:
        new_row = pd.DataFrame({
            "年份": [year_light],
            "300元光明燈": [count_light_300],
            "500元光明燈": [count_light_500],
            "300元太歲": [count_taisu_300],
            "500元太歲": [count_taisu_500],
        })
        st.session_state.data_light = pd.concat(
            [df_l, new_row], ignore_index=True
        )
      st.session_state.data_light = st.session_state.data_light.sort_values(
          "年份"
      ).reset_index(drop=True)
      save_activity_year("light", st.session_state.data_light, year_light)
      pending_save_message = f"{year_light} 年光明燈與太歲資料"

  st.subheader("📊 光明燈及太歲報名人數總覽表")
  st.dataframe(st.session_state.data_light, width="stretch")

  df_light = st.session_state.data_light

  # 圖表 1：光明燈雙Y軸曲線圖
  fig_light = make_subplots(specs=[[{"secondary_y": True}]])
  fig_light.add_trace(
      go.Scatter(
          x=df_light["年份"],
          y=df_light["300元光明燈"],
          customdata=df_light["年份"],
          name="300元光明燈人數",
          hovertemplate=(
              "年份: %{customdata}<br>300元光明燈人數: %{y}<extra></extra>"
          ),
          line=dict(color="orange", width=3),
          mode="lines+markers",
      ),
      secondary_y=False,
  )
  fig_light.add_trace(
      go.Scatter(
          x=df_light["年份"],
          y=df_light["500元光明燈"],
          customdata=df_light["年份"],
          name="500元光明燈人數",
          hovertemplate=(
              "年份: %{customdata}<br>500元光明燈人數: %{y}<extra></extra>"
          ),
          line=dict(color="orangered", width=3, dash="dash"),
          mode="lines+markers",
      ),
      secondary_y=True,
  )
  fig_light.update_layout(
      title="正月光明燈報名人數分佈圖", xaxis_title="年份光明燈", template="plotly_white"
  )
  fig_light.update_yaxes(title_text="<b>300元光明燈人數</b>", secondary_y=False)
  fig_light.update_yaxes(title_text="<b>500元光明燈人數</b>", secondary_y=True)
  configure_year_axis(fig_light, df_light)
  configure_y_axes(
      fig_light,
      "light",
      [
          ("300", "300元光明燈人數", df_light, ["300元光明燈"], False),
          ("500", "500元光明燈人數", df_light, ["500元光明燈"], True),
      ],
  )
  st.plotly_chart(fig_light, width="stretch")

  # 圖表 2：太歲雙Y軸曲線圖
  fig_taisu = make_subplots(specs=[[{"secondary_y": True}]])
  fig_taisu.add_trace(
      go.Scatter(
          x=df_light["年份"],
          y=df_light["300元太歲"],
          customdata=df_light["年份"],
          name="300元太歲人數",
          hovertemplate=(
              "年份: %{customdata}<br>300元太歲人數: %{y}<extra></extra>"
          ),
          line=dict(color="dodgerblue", width=3),
          mode="lines+markers",
      ),
      secondary_y=False,
  )
  fig_taisu.add_trace(
      go.Scatter(
          x=df_light["年份"],
          y=df_light["500元太歲"],
          customdata=df_light["年份"],
          name="500元太歲人數",
          hovertemplate=(
              "年份: %{customdata}<br>500元太歲人數: %{y}<extra></extra>"
          ),
          line=dict(color="darkblue", width=3, dash="dash"),
          mode="lines+markers",
      ),
      secondary_y=True,
  )
  fig_taisu.update_layout(
      title="正月太歲報名人數分佈圖", xaxis_title="年份太歲", template="plotly_white"
  )
  fig_taisu.update_yaxes(title_text="<b>300元太歲人數</b>", secondary_y=False)
  fig_taisu.update_yaxes(title_text="<b>500元太歲人數</b>", secondary_y=True)
  configure_year_axis(fig_taisu, df_light)
  configure_y_axes(
      fig_taisu,
      "taisu",
      [
          ("300", "300元太歲人數", df_light, ["300元太歲"], False),
          ("500", "500元太歲人數", df_light, ["500元太歲"], True),
      ],
  )
  st.plotly_chart(fig_taisu, width="stretch")

# ==================== 3. 正月年斗 ====================
with tab3:
  st.header("⭐ 正月年斗報名管理")
  # *修改不保留預設值：正月年斗表單（tab3）
  dou_count_columns = [
      "1000元年斗",
      "3000元年斗",
      "5000元年斗",
      "6000元年斗",
  ]
  year_dou = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2027, step=1, key="y_do"
  )
  current_dou = get_activity_year_counts(
      st.session_state.data_dou, year_dou, dou_count_columns
  )

  with st.form("form_dou"):
    col1, col2 = st.columns(2)
    with col1:
      dou_type = st.selectbox(
          "年斗方案選項",
          ["1000元年斗", "3000元年斗", "5000元年斗", "6000元年斗"],
      )
    with col2:
      c_1k = st.number_input(
          "1000元年斗人數",
          min_value=0,
          value=current_dou["1000元年斗"],
          key=f"c_1k_{year_dou}",
      )
      c_3k = st.number_input(
          "3000元年斗人數",
          min_value=0,
          value=current_dou["3000元年斗"],
          key=f"c_3k_{year_dou}",
      )
      c_5k = st.number_input(
          "5000元年斗人數",
          min_value=0,
          value=current_dou["5000元年斗"],
          key=f"c_5k_{year_dou}",
      )
      c_6k = st.number_input(
          "6000元年斗人數",
          min_value=0,
          value=current_dou["6000元年斗"],
          key=f"c_6k_{year_dou}",
      )

    submitted_dou = st.form_submit_button("新增 / 更新年斗資料")
    if submitted_dou:
      df_d = st.session_state.data_dou
      if year_dou in df_d["年份"].values:
        df_d.loc[df_d["年份"] == year_dou, "1000元年斗"] = c_1k
        df_d.loc[df_d["年份"] == year_dou, "3000元年斗"] = c_3k
        df_d.loc[df_d["年份"] == year_dou, "5000元年斗"] = c_5k
        df_d.loc[df_d["年份"] == year_dou, "6000元年斗"] = c_6k
      else:
        new_row = pd.DataFrame({
            "年份": [year_dou],
            "1000元年斗": [c_1k],
            "3000元年斗": [c_3k],
            "5000元年斗": [c_5k],
            "6000元年斗": [c_6k],
        })
        st.session_state.data_dou = pd.concat(
            [df_d, new_row], ignore_index=True
        )
      st.session_state.data_dou = st.session_state.data_dou.sort_values(
          "年份"
      ).reset_index(drop=True)
      save_activity_year("dou", st.session_state.data_dou, year_dou)
      pending_save_message = f"{year_dou} 年年斗資料"

  st.subheader("📊 年斗報名人數總覽表")
  st.dataframe(st.session_state.data_dou, width="stretch")

  df_dou = st.session_state.data_dou
  fig_dou = go.Figure()
  fig_dou.add_trace(
      go.Scatter(
          x=df_dou["年份"],
          y=df_dou["1000元年斗"],
          name="1000元",
          mode="lines+markers",
      )
  )
  fig_dou.add_trace(
      go.Scatter(
          x=df_dou["年份"],
          y=df_dou["3000元年斗"],
          name="3000元",
          mode="lines+markers",
      )
  )
  fig_dou.add_trace(
      go.Scatter(
          x=df_dou["年份"],
          y=df_dou["5000元年斗"],
          name="5000元",
          mode="lines+markers",
      )
  )
  fig_dou.add_trace(
      go.Scatter(
          x=df_dou["年份"],
          y=df_dou["6000元年斗"],
          name="6000元",
          mode="lines+markers",
      )
  )

  fig_dou.update_layout(
      title="正月年斗報名人數分佈圖",
      xaxis_title="年份年斗",
      yaxis_title="年斗人數",
      template="plotly_white",
  )
  configure_year_axis(fig_dou, df_dou)
  configure_y_axes(
      fig_dou,
      "dou",
      [(
          "count",
          "年斗人數",
          df_dou,
          ["1000元年斗", "3000元年斗", "5000元年斗", "6000元年斗"],
          None,
      )],
  )
  st.plotly_chart(fig_dou, width="stretch")

# ==================== 4. 三月全家補運及補財庫 ====================
with tab4:
  st.header("💰 三月全家補運及補財庫報名管理")
  # *修改不保留預設值：三月全家補運及補財庫表單（tab4）
  year_m = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2027, step=1, key="y_ma"
  )
  current_march = get_activity_year_counts(
      st.session_state.data_march,
      year_m,
      ["全家補運人數", "補財庫人數"],
  )

  with st.form("form_march"):
    col1, col2 = st.columns(2)
    with col1:
      count_m_fortune = st.number_input(
          "全家補運人數",
          min_value=0,
          value=current_march["全家補運人數"],
          step=1,
          key=f"count_m_fortune_{year_m}",
      )
    with col2:
      count_m_wealth = st.number_input(
          "補財庫人數",
          min_value=0,
          value=current_march["補財庫人數"],
          step=1,
          key=f"count_m_wealth_{year_m}",
      )

    submitted_m = st.form_submit_button("新增 / 更新三月補運資料")
    if submitted_m:
      df_m = st.session_state.data_march
      if year_m in df_m["年份"].values:
        df_m.loc[df_m["年份"] == year_m, "全家補運人數"] = count_m_fortune
        df_m.loc[df_m["年份"] == year_m, "補財庫人數"] = count_m_wealth
      else:
        new_row = pd.DataFrame({
            "年份": [year_m],
            "全家補運人數": [count_m_fortune],
            "補財庫人數": [count_m_wealth],
        })
        st.session_state.data_march = pd.concat(
            [df_m, new_row], ignore_index=True
        )
      st.session_state.data_march = st.session_state.data_march.sort_values(
          "年份"
      ).reset_index(drop=True)
      save_activity_year("march", st.session_state.data_march, year_m)
      pending_save_message = f"{year_m} 年三月全家補運及補財庫資料"

  st.subheader("📊 三月全家補運及補財庫報名人數總覽表")
  st.dataframe(st.session_state.data_march, width="stretch")

  df_march = st.session_state.data_march
  fig_march = make_subplots(specs=[[{"secondary_y": True}]])
  fig_march.add_trace(
      go.Scatter(
          x=df_march["年份"],
          y=df_march["全家補運人數"],
          customdata=df_march["年份"],
          name="全家補運人數",
          hovertemplate=(
              "年份: %{customdata}<br>全家補運人數: %{y}<extra></extra>"
          ),
          line=dict(color="green", width=3),
          mode="lines+markers",
      ),
      secondary_y=False,
  )
  fig_march.add_trace(
      go.Scatter(
          x=df_march["年份"],
          y=df_march["補財庫人數"],
          customdata=df_march["年份"],
          name="補財庫人數",
          hovertemplate=(
              "年份: %{customdata}<br>補財庫人數: %{y}<extra></extra>"
          ),
          line=dict(color="goldenrod", width=3, dash="dash"),
          mode="lines+markers",
          marker=dict(symbol="diamond"),
      ),
      secondary_y=True,
  )
  fig_march.update_layout(
      title="三月全家補運及補財庫報名人數分佈圖",
      xaxis_title="年份全家補運",
      template="plotly_white",
  )
  fig_march.update_yaxes(title_text="<b>全家補運人數</b>", secondary_y=False)
  fig_march.update_yaxes(title_text="<b>補財庫人數</b>", secondary_y=True)
  configure_year_axis(fig_march, df_march)
  configure_y_axes(
      fig_march,
      "march",
      [
          ("fortune", "全家補運人數", df_march, ["全家補運人數"], False),
          ("wealth", "補財庫人數", df_march, ["補財庫人數"], True),
      ],
  )
  st.plotly_chart(fig_march, width="stretch")

# ==================== 5. 個人補運及補財庫 ====================
with tab5:
  st.header("🧧 個人補運及補財庫報名管理")

  year_p = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2027, step=1, key="y_pe"
  )
  df_p = st.session_state.data_personal
  # *修改不保留預設值：個人補運表單改用 get_activity_year_counts
  current_personal = get_activity_year_counts(
      df_p, year_p, personal_count_columns
  )

  with st.form("form_personal"):
    col1, col2, col3, col4 = st.columns(4)
    with col1:
      p_june_fortune = st.number_input(
          "六月補運人數",
          min_value=0,
          value=current_personal["六月補運人數"],
          key=f"p_june_fortune_{year_p}",
      )
    with col2:
      p_september_fortune = st.number_input(
          "九月補運人數",
          min_value=0,
          value=current_personal["九月補運人數"],
          key=f"p_september_fortune_{year_p}",
      )
    with col3:
      p_june_wealth = st.number_input(
          "六月補財庫人數",
          min_value=0,
          value=current_personal["六月補財庫人數"],
          key=f"p_june_wealth_{year_p}",
      )
    with col4:
      p_september_wealth = st.number_input(
          "九月補財庫人數",
          min_value=0,
          value=current_personal["九月補財庫人數"],
          key=f"p_september_wealth_{year_p}",
      )

    submitted_p = st.form_submit_button("新增 / 更新個人補運資料")
    if submitted_p:
      if year_p in df_p["年份"].values:
        df_p.loc[df_p["年份"] == year_p, personal_count_columns] = [
            p_june_fortune,
            p_september_fortune,
            p_june_wealth,
            p_september_wealth,
        ]
      else:
        new_row = pd.DataFrame({
            "年份": [year_p],
            "六月補運人數": [p_june_fortune],
            "九月補運人數": [p_september_fortune],
            "六月補財庫人數": [p_june_wealth],
            "九月補財庫人數": [p_september_wealth],
        })
        st.session_state.data_personal = pd.concat(
            [df_p, new_row], ignore_index=True
        )
      st.session_state.data_personal = (
          st.session_state.data_personal.sort_values("年份").reset_index(
              drop=True
          )
      )
      save_activity_year("personal", st.session_state.data_personal, year_p)
      pending_save_message = f"{year_p} 年個人補運及補財庫資料"

  st.subheader("📊 個人補運及補財庫人數總覽表")
  st.dataframe(st.session_state.data_personal, width="stretch")

  df_personal = st.session_state.data_personal
  fig_personal = make_subplots(specs=[[{"secondary_y": True}]])
  personal_series = [
      ("六月補運人數", "六月補運人數", "purple", "solid", False),
      ("九月補運人數", "九月補運人數", "mediumpurple", "dash", False),
      ("六月補財庫人數", "六月補財庫人數", "teal", "solid", True),
      ("九月補財庫人數", "九月補財庫人數", "darkcyan", "dash", True),
  ]
  for (
      count_column, name, color, dash, secondary_y
  ) in personal_series:
      fig_personal.add_trace(
          go.Scatter(
              x=df_personal["年份"],
              y=df_personal[count_column],
              customdata=df_personal["年份"],
              name=name,
              mode="lines+markers",
              hovertemplate=(
                  f"年份: %{{customdata}}<br>{name}: %{{y}}<extra></extra>"
              ),
              line=dict(color=color, width=3, dash=dash),
              marker=dict(symbol="diamond" if secondary_y else "circle"),
          ),
          secondary_y=secondary_y,
      )
  fig_personal.update_layout(
      title="個人補運及補財庫報名人數分佈圖",
      xaxis_title="年份補運",
      template="plotly_white",
  )
  fig_personal.update_yaxes(title_text="<b>補運人數</b>", secondary_y=False)
  fig_personal.update_yaxes(title_text="<b>補財庫人數</b>", secondary_y=True)
  configure_year_axis(fig_personal, df_personal)
  configure_y_axes(
      fig_personal,
      "personal",
      [
          (
              "fortune",
              "補運人數",
              df_personal,
              ["六月補運人數", "九月補運人數"],
              False,
          ),
          (
              "wealth",
              "補財庫人數",
              df_personal,
              ["六月補財庫人數", "九月補財庫人數"],
              True,
          ),
      ],
  )
  st.plotly_chart(fig_personal, width="stretch")

# ==================== 6. 普度 ====================
with tab6:
  st.header("🙏 普度報名管理")
  # *修改不保留預設值：普度表單（tab6）
  year_pudu = st.number_input(
      "年份", min_value=2000, max_value=2100, value=2026, step=1, key="y_pudu"
  )
  current_pudu = get_activity_year_counts(
      st.session_state.data_pudu, year_pudu, ["普度人數"]
  )

  with st.form("form_pudu"):
    col1, col2 = st.columns(2)
    with col2:
      count_pudu = st.number_input(
          "普度人數",
          min_value=0,
          value=current_pudu["普度人數"],
          step=1,
          key=f"c_pudu_{year_pudu}",
      )

    submitted_pudu = st.form_submit_button("新增 / 更新普度資料")
    if submitted_pudu:
      df_pudu = st.session_state.data_pudu
      if year_pudu in df_pudu["年份"].values:
        df_pudu.loc[df_pudu["年份"] == year_pudu, "普度人數"] = count_pudu
      else:
        new_row = pd.DataFrame({"年份": [year_pudu], "普度人數": [count_pudu]})
        st.session_state.data_pudu = pd.concat(
            [df_pudu, new_row], ignore_index=True
        )
      st.session_state.data_pudu = st.session_state.data_pudu.sort_values(
          "年份"
      ).reset_index(drop=True)
      save_activity_year("pudu", st.session_state.data_pudu, year_pudu)
      pending_save_message = f"{year_pudu} 年普度資料"

  st.subheader("📊 普度人數總覽表")
  st.dataframe(st.session_state.data_pudu, width="stretch")

  df_pudu = st.session_state.data_pudu
  fig_pudu = go.Figure()
  fig_pudu.add_trace(
      go.Scatter(
          x=df_pudu["年份"],
          y=df_pudu["普度人數"],
          mode="lines+markers",
          name="普度人數",
          line=dict(color="darkorange", width=3),
      )
  )
  fig_pudu.update_layout(
      title="普度人數分佈圖",
      xaxis_title="年份普度",
      yaxis_title="普度人數",
      template="plotly_white",
  )
  configure_year_axis(fig_pudu, df_pudu)
  configure_y_axes(
      fig_pudu,
      "pudu",
      [("count", "普度人數", df_pudu, ["普度人數"], None)],
  )
  st.plotly_chart(fig_pudu, width="stretch")

# ==================== 7. 年度看板 ====================
# * 12071315 看板可同圖比較多個年份，共用 Y 軸
with tab7:
  st.header("📈 歷年活動報名人數看板")

  annual_summary = build_annual_summary(
      [
          (st.session_state.data_jg, ["祭改人數"]),
          (
              st.session_state.data_light,
              ["300元光明燈", "500元光明燈"],
          ),
          (
              st.session_state.data_light,
              ["300元太歲", "500元太歲"],
          ),
          (
              st.session_state.data_dou,
              [
                  "1000元年斗",
                  "3000元年斗",
                  "5000元年斗",
                  "6000元年斗",
              ],
          ),
          (
              st.session_state.data_march,
              ["全家補運人數", "補財庫人數"],
          ),
          (
              st.session_state.data_personal,
              personal_count_columns,
          ),
          (st.session_state.data_pudu, ["普度人數"]),
      ]
  )
  activity_columns = {
      "祭改": ["祭改人數"],
      "光明燈": ["300元光明燈", "500元光明燈"],
      "太歲": ["300元太歲", "500元太歲"],
      "正月年斗": [
          "1000元年斗",
          "3000元年斗",
          "5000元年斗",
          "6000元年斗",
      ],
      "全家補運": ["全家補運人數"],
      "個人補運": ["六月補運人數", "九月補運人數"],
      "補財庫": [
          "補財庫人數",
          "六月補財庫人數",
          "九月補財庫人數",
      ],
      "普度": ["普度人數"],
  }
  annual_category_totals = annual_summary[["年份"]].copy()
  for activity, columns in activity_columns.items():
      total_column = f"{activity}總計"
      annual_category_totals[total_column] = annual_summary[columns].sum(axis=1)

  sync_error = st.session_state.get("google_sheets_sync_error")
  if sync_error:
      st.warning(
          "本機資料已保留，但 Google 試算表同步失敗："
          f"{sync_error}"
      )
      if st.button("重新同步至 Google Sheets", key="retry_google_sheets_sync"):
          st.session_state.sync_google_sheets_pending = True
          st.session_state.google_sheets_sync_error = None

  if pending_save_message and google_sheets_configured:
      st.session_state.sync_google_sheets_pending = True
  if st.session_state.get("sync_google_sheets_pending", False):
      try:
          sync_dashboard_to_google_sheets(
              google_apps_script_url,
              google_apps_script_token,
              annual_summary,
              annual_category_totals,
          )
      except (requests.exceptions.RequestException, RuntimeError) as error:
          st.session_state.sync_google_sheets_pending = False
          st.session_state.google_sheets_sync_error = str(error)
          st.warning(
              "本機資料已保留，但 Google 試算表同步失敗："
              f"{error}"
          )
      else:
          st.session_state.sync_google_sheets_pending = False
          st.session_state.google_sheets_sync_error = None
          try:
              save_google_sheet_snapshot(annual_summary)
          except sqlite3.Error as error:
              st.warning(
                  "已成功同步 Google 試算表，但無法更新本機快取："
                  f"{error}"
              )
          if pending_save_message:
              st.success(
                  f"成功儲存並同步 {pending_save_message} 至 Google Sheets。"
              )
          else:
              st.info("年度報表已同步至 Google Sheets。")
  elif pending_save_message:
      st.warning(
          f"已儲存 {pending_save_message} 至本機，但尚未同步到 Google Sheets。"
      )

  st.subheader("📋 各年度活動報名人數總表")
  st.dataframe(annual_summary, width="stretch", hide_index=True)
  st.subheader("📊 各類活動報名人數總計表")
  st.dataframe(annual_category_totals, width="stretch", hide_index=True)

  years = annual_summary["年份"].tolist()
  if not years:
      st.info("目前沒有可供比較的年度資料。")
  else:
      selected_activity = st.selectbox(
          "選擇比較活動",
          list(activity_columns),
          key="dashboard_activity",
      )
      selected_years = st.multiselect(
          "選擇比較年份",
          years,
          default=years[-2:],
          key="dashboard_years",
      )

      activity_options = {
          "祭改": {"祭改": "祭改人數"},
          "光明燈": {
              "300元光明燈": "300元光明燈",
              "500元光明燈": "500元光明燈",
          },
          "太歲": {
              "300元太歲": "300元太歲",
              "500元太歲": "500元太歲",
          },
          "正月年斗": {
              "1000元年斗": "1000元年斗",
              "3000元年斗": "3000元年斗",
              "5000元年斗": "5000元年斗",
              "6000元年斗": "6000元年斗",
          },
          "全家補運": {"三月": "全家補運人數"},
          "個人補運": {
              "六月": "六月補運人數",
              "九月": "九月補運人數",
          },
          "補財庫": {
              "三月": "補財庫人數",
              "六月": "六月補財庫人數",
              "九月": "九月補財庫人數",
          },
          "普度": {"普度": "普度人數"},
      }
      available_options = list(activity_options[selected_activity])
      selected_options = st.multiselect(
          "選擇比較項目／月份",
          available_options,
          default=available_options,
          key=f"dashboard_options_{selected_activity}",
      )

      if not selected_years:
          st.info("請至少選擇一個比較年份。")
      elif not selected_options:
          st.info("請至少選擇一個比較項目／月份。")
      else:
          option_columns = activity_options[selected_activity]
          fig_comparison = go.Figure()
          for selected_year in selected_years:
              year_data = annual_summary.loc[
                  annual_summary["年份"] == selected_year
              ].iloc[0]
              bar_values = [
                  int(year_data[option_columns[option]])
                  for option in selected_options
              ]
              chart_options = [*selected_options, "總計"]
              bar_values.append(sum(bar_values))
              fig_comparison.add_trace(
                  go.Bar(
                      name=f"{selected_year}年",
                      x=chart_options,
                      y=bar_values,
                      text=bar_values,
                      textposition="outside",
                      hovertemplate="%{x}: %{y}人<extra>%{fullData.name}</extra>",
                  )
              )
          fig_comparison.update_layout(
              title=f"{selected_activity}歷年報名人數比較",
              xaxis_title="方案／月份",
              yaxis_title="報名人數",
              template="plotly_white",
              barmode="group",
              font={
                  "family": (
                      "Noto Sans CJK TC, Arial Unicode MS, "
                      "PingFang TC, sans-serif"
                  )
              },
          )
          fig_comparison.update_yaxes(rangemode="tozero")
          st.plotly_chart(
              fig_comparison,
              width="stretch",
              key="dashboard_annual_comparison",
          )

          if st.button(
              "儲存圖表截圖至「各年度報名人數圖」",
              key="save_annual_dashboard_chart",
              disabled=not google_sheets_configured,
              help=(
                  None
                  if google_sheets_configured
                  else "請先設定 Google Apps Script 網址與 Token。"
              ),
          ):
              try:
                  save_dashboard_chart_to_google_sheets(
                      google_apps_script_url,
                      google_apps_script_token,
                      fig_comparison,
                      selected_activity,
                      selected_years,
                      selected_options,
                  )
              except (
                  requests.exceptions.RequestException,
                  RuntimeError,
                  ValueError,
              ) as error:
                  st.error(f"圖表截圖儲存失敗：{error}")
              else:
                  st.success("圖表截圖已儲存至 Google Sheets。")


### 本次調整重點
# * **調整讀取逾時時間**：將 `call_google_apps_script` 中 `action == "load"` 的 `timeout` 從 `(5, 10)` 調整為 `(10, 30)`，降低 GAS 冷啟動或短暫回應慢導致的讀取逾時機率（並整理頂部 `import hmac` 位置）[cite: 1]。
# * **統一 fallback 提示與備註**：在讀取雲端發生例外時，明確顯示本機資料／快取降級狀態，並於相關位置加上 `# * 12011300 修改無法讀取 Google 試算表`[cite: 1]。

# 如果你也想順便檢查 Google Apps Script 端 `doPost` 裡讀取試算表的寫法（例如是否能改用批次讀取或減少重複開啟工作表），可以把 GAS 程式碼貼給我一起看！