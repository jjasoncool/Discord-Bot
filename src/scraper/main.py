"""
主爬蟲程式
負責定時任務調度和程式入口
同時啟動 API 服務供 Discord Bot 使用
"""
import schedule
import time
import threading
from curl_cffi import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv
import uvicorn

from container import ServiceContainer
from services.fb_scraper_service import FBScraperService
from utils.logger import get_logger, log_startup_info

# 載入環境變數
load_dotenv()

# 建立 logger
logger = get_logger('main')


#: 0 URL、開頁出錯、等不到資料庫沒存成時隔多久補抓（從上一次跑完算）
FB_EMPTY_URL_RETRY_DELAY_MINUTES = 20
#: 每輪最多補抓幾次。補抓會往後飄，靠時間湊到下一輪的話，第三次會排在排程之後幾分鐘、連打兩次，所以用次數擋
FB_EMPTY_URL_MAX_RETRIES = 2
fb_retry_scheduled_at = None
fb_retries_done = 0
fb_task_running = False


def article_scrape_task():
    """官方文章爬蟲任務（爬完推送 /notify/article，對稱 fb_scrape_task）"""
    container = ServiceContainer()

    try:
        # 建立資料庫表格
        container.create_database_tables()

        # 建立爬蟲服務並執行
        scraper_service = container.create_scraper_service()
        success = scraper_service.scrape_articles()

        if success:
            logger.info("爬蟲任務執行成功")
            # 推送通知 Discord Bot（改準即時，對稱 FB）；bot 端拉最近未發的文章發出
            _notify_discord_bot("article", {})
        else:
            logger.warning("爬蟲任務執行失敗")

    except Exception as e:
        logger.error(f"爬蟲任務發生未預期錯誤: {str(e)}", exc_info=True)
    finally:
        # 確保資源清理
        if 'scraper_service' in locals():
            scraper_service.db_manager.close()


def fb_scrape_task(is_retry: bool = False):
    """Facebook 爬蟲任務；is_retry=True 是 0 URL、出錯或沒存成之後的補抓，其餘是新的一輪，補抓次數重算。"""
    global fb_retry_scheduled_at, fb_retries_done, fb_task_running

    if fb_task_running:
        logger.warning("Facebook 爬蟲任務已在執行中，略過本次重複觸發")
        return

    fb_task_running = True
    try:
        if not is_retry:
            # 新的一輪接手：還沒跑的補抓取消，不然幾分鐘內會再打一次
            fb_retry_scheduled_at = None
            fb_retries_done = 0
        logger.info("開始執行 Facebook 爬蟲任務")
        fb_service = FBScraperService()
        results = fb_service.scrape_facebook_posts()
        retry_reason = getattr(fb_service, "last_retry_reason", "")

        if fb_service.last_links_found:
            logger.info(
                f"Facebook 爬蟲任務完成，取得 {fb_service.last_links_found} 個連結，開了 {len(results)} 篇貼文頁"
            )
            fb_retry_scheduled_at = None
            # 全部不用開貼文頁也要通知：bot 只靠這個通知才會補送之前沒送成的貼文。
            # 沒存成的那輪也通知：一輪存兩次（圖文、影片），先存成的那批不用等補抓
            _notify_discord_bot("fb", {"count": len(results)})
        if retry_reason:
            # 0 URL、出錯、讀到了卻沒存成都補抓：多半是那一次載入沒給內容、瀏覽器卡住或資料庫一直被鎖住，隔一陣子再做常常就好
            if fb_retries_done >= FB_EMPTY_URL_MAX_RETRIES:
                logger.warning("Facebook 已補抓 %s 次仍失敗（%s），等下一輪排程", fb_retries_done, retry_reason)
            else:
                fb_retry_scheduled_at = datetime.now() + timedelta(minutes=FB_EMPTY_URL_RETRY_DELAY_MINUTES)
                logger.warning(
                    "Facebook 本輪失敗（%s），已排入 %s 分鐘後補抓（已補抓 %s 次）：scheduled_at=%s",
                    retry_reason,
                    FB_EMPTY_URL_RETRY_DELAY_MINUTES,
                    fb_retries_done,
                    fb_retry_scheduled_at.isoformat(),
                )
        elif not fb_service.last_links_found:
            logger.warning("Facebook 爬蟲任務完成，但未抓取到貼文")

    except Exception as e:
        logger.error(f"Facebook 爬蟲任務發生未預期錯誤: {str(e)}", exc_info=True)
    finally:
        fb_task_running = False


def run_pending_fb_retry_if_needed():
    """若先前那一輪 0 URL、出錯或沒存成，於指定時間補抓；僅由單一主迴圈呼叫。"""
    global fb_retry_scheduled_at, fb_retries_done, fb_task_running

    if fb_retry_scheduled_at is None:
        return
    if fb_task_running:
        return

    now = datetime.now()
    if now < fb_retry_scheduled_at:
        return

    scheduled_at = fb_retry_scheduled_at
    fb_retry_scheduled_at = None
    fb_retries_done += 1
    logger.info(
        "開始執行 Facebook 延後補抓任務：scheduled_at=%s now=%s",
        scheduled_at.isoformat(),
        now.isoformat(),
    )
    fb_scrape_task(is_retry=True)


def ptt_scrape_task():
    """PTT 爬蟲任務（抓搜尋第一頁文章列表）"""
    container = ServiceContainer()
    try:
        logger.info("開始執行 PTT 爬蟲任務")

        # 保險建立資料表
        container.create_database_tables()

        ptt_service = container.create_ptt_scraper_service()
        result = ptt_service.fetch_ptt_articles_with_content()

        saved_count = ptt_service.save_articles_to_db(result.get("articles", []))
        ptt_service.db_manager.commit()

        if result.get("ok"):
            logger.info(
                "PTT 爬蟲任務完成: status=%s, article_count=%s, detailed_count=%s, saved_count=%s, title=%s",
                result.get("status_code"),
                result.get("article_count"),
                result.get("detailed_count", 0),
                saved_count,
                result.get("title"),
            )
        else:
            logger.warning("PTT 爬蟲任務完成，但頁面驗證未通過")

    except Exception as e:
        logger.error(f"PTT 爬蟲任務發生未預期錯誤: {str(e)}", exc_info=True)
    finally:
        if 'ptt_service' in locals() and getattr(ptt_service, 'db_manager', None):
            ptt_service.db_manager.close()


DISCORD_BOT_NOTIFY_URL = "http://discord-bot:5000"


def _notify_discord_bot(source: str, payload: dict = None):
    """通知 Discord Bot 有新資料可處理。失敗只 log，不阻斷排程。"""
    try:
        from config import notify_headers
        url = f"{DISCORD_BOT_NOTIFY_URL}/notify/{source}"
        resp = requests.post(url, json=payload or {}, headers=notify_headers(), timeout=10)
        logger.info("已通知 Discord Bot: %s status=%s", url, resp.status_code)
    except Exception as e:
        logger.warning("通知 Discord Bot 失敗（不影響排程）: %s", e)


def _format_bahamut_stats(stats: dict, save_seconds: float = 0.0) -> str:
    """一輪的耗時與請求量（逐筆請求 log 在 WARNING 等級下看不到，靠這行知道時間花在哪）。"""
    if not stats:
        return "（無統計）"
    return (
        f"抓取 {stats.get('elapsed_seconds', 0):.0f} 秒（其中等待 {stats.get('sleep_seconds', 0):.0f} 秒）、"
        f"寫入 {save_seconds:.0f} 秒｜請求 {stats.get('requests', 0)} 次"
        f"（留言 XHR {stats.get('xhr_requests', 0)} 次）、頁面 {stats.get('pages', 0)} 頁"
    )


def _run_bahamut_scrape(service, label: str, notify: bool = True):
    """執行一輪巴哈抓取 + 寫 DB + 通知（notify=False 只存不通知）。"""
    try:
        result = service.fetch_bahamut_articles_with_content()
    except Exception:
        # 例外本身（含 traceback）由呼叫端記；這裡補一行這一輪做到哪、花了多久
        logger.warning("Bahamut 爬蟲任務中斷 [%s]｜%s", label, _format_bahamut_stats(getattr(service, "last_stats", None)))
        raise
    if result.get("ok"):
        save_started = time.monotonic()
        saved_count = service.save_articles_to_db(result.get("articles", []))
        service.db_manager.commit()
        save_seconds = time.monotonic() - save_started

        from config import BAHAMUT_CONFIG
        output_path = None
        if BAHAMUT_CONFIG.get("export_sample_json", False):
            output_path = service.export_sample_json(result)

        logger.info(
            "Bahamut 爬蟲任務完成 [%s]: article_count=%s, detailed_count=%s, saved_count=%s, output=%s｜%s",
            label,
            result.get("article_count", 0),
            result.get("detailed_count", 0),
            saved_count,
            output_path,
            _format_bahamut_stats(result.get("stats"), save_seconds),
        )

        if notify:
            _notify_discord_bot("bahamut", {"board_id": "74934", "count": saved_count})
    else:
        logger.warning(
            "Bahamut 爬蟲任務未完成 [%s]: error=%s gate=%s｜%s",
            label,
            result.get("error"),
            result.get("gate", {}),
            _format_bahamut_stats(result.get("stats")),
        )


def bahamut_scrape_task():
    """Bahamut 爬蟲任務：預設公開看板 + 額外子看板（順序執行，避免觸發 anti-bot）"""
    from config import BAHAMUT_CONFIG
    base_url = BAHAMUT_CONFIG["target_board_url"]
    container = ServiceContainer()

    try:
        logger.info("開始執行 Bahamut 爬蟲任務")
        container.create_database_tables()

        # 第 1 輪：預設公開看板
        service = container.create_bahamut_scraper_service()
        service.target_board_url = base_url
        _run_bahamut_scrape(service, "公開看板")
        service.db_manager.close()

        # 第 2 輪：額外子看板（config 有設定才跑）
        extra_subbsn = BAHAMUT_CONFIG.get("subbsn", "").strip()
        if extra_subbsn:
            service2 = container.create_bahamut_scraper_service()
            sep = "&" if "?" in base_url else "?"
            service2.target_board_url = f"{base_url}{sep}subbsn={extra_subbsn}"
            service2.board_start_page = 1
            service2.board_end_page = 1  # 子看板只抓第 1 頁
            logger.info("額外子看板抓取: %s", service2.target_board_url)
            _run_bahamut_scrape(service2, f"subbsn={extra_subbsn}", notify=False)
            service2.db_manager.close()

    except Exception as e:
        logger.error(f"Bahamut 爬蟲任務發生未預期錯誤: {str(e)}", exc_info=True)


def start_api_server():
    """啟動 API 服務器"""
    from api_server import app
    logger.info("啟動 API 服務器於 port 8000")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        log_level="info"
    )


def hkepc_scrape_task():
    """HKEPC 爬蟲任務（系統設備 / 硬體新知）。

    首次（DB 無 hardware_news）抓 first_run_limit 篇種子；之後每輪抓 pages_per_tag 頁。
    """
    container = ServiceContainer()
    hkepc_service = None
    try:
        logger.info("開始執行 HKEPC 爬蟲任務")
        container.create_database_tables()

        hkepc_service = container.create_hkepc_scraper_service()

        from db.models import HardwareNews
        existing = hkepc_service.db_manager.session.query(HardwareNews).count()
        first_run = existing == 0

        result = hkepc_service.scrape(first_run=first_run)
        hkepc_service.db_manager.commit()
        saved = result.get("saved", 0)
        logger.info(
            "HKEPC 爬蟲任務完成: first_run=%s fetched=%s saved=%s",
            first_run, result.get("fetched"), saved,
        )
        # push：抓完通知 bot 立刻發（it_article 主題層）
        _notify_discord_bot("it_article", {"count": saved})
    except Exception as e:
        logger.error(f"HKEPC 爬蟲任務發生未預期錯誤: {str(e)}", exc_info=True)
    finally:
        if hkepc_service is not None:
            hkepc_service.db_manager.close()


def main():
    """主程式入口"""
    # 記錄啟動資訊
    log_startup_info()

    # 載入環境變數
    load_dotenv()

    # 在背景執行緒中啟動 API 服務器
    api_thread = threading.Thread(target=start_api_server, daemon=True)
    api_thread.start()
    logger.info("API 服務器已在背景啟動")

    # 用 thread 包裝，避免各論壇互相阻塞
    def _run_in_thread(func):
        def wrapper():
            t = threading.Thread(target=func, daemon=True)
            t.start()
        return wrapper

    # 設定定時任務（各自獨立 thread）
    schedule.every(15).minutes.do(_run_in_thread(article_scrape_task))
    # 官方多半在整點發文，固定 :05 抓才不會晚將近一小時；固定時間，重啟也不會換
    schedule.every().hour.at(":05").do(_run_in_thread(fb_scrape_task))
    schedule.every(1).hours.do(_run_in_thread(ptt_scrape_task))
    schedule.every(1).hours.do(_run_in_thread(bahamut_scrape_task))
    schedule.every(1).hours.do(_run_in_thread(hkepc_scrape_task))

    # 立即執行一次（各自獨立 thread，不互相等）
    logger.info("執行初始爬蟲任務（各論壇並行）")
    for task in [fb_scrape_task, article_scrape_task, ptt_scrape_task, bahamut_scrape_task, hkepc_scrape_task]:
        threading.Thread(target=task, daemon=True).start()

    # 啟動定時任務循環
    logger.info("定時任務已啟動：每15分鐘執行文章爬蟲，每小時 :05 執行 Facebook，每1小時執行 PTT/Bahamut 爬蟲")
    while True:
        try:
            schedule.run_pending()
            run_pending_fb_retry_if_needed()
            time.sleep(60)  # 每分鐘檢查一次
        except KeyboardInterrupt:
            logger.info("程式被用戶中斷")
            break
        except Exception as e:
            logger.error(f"定時任務循環發生錯誤: {str(e)}", exc_info=True)
            time.sleep(60)


if __name__ == "__main__":
    main()
