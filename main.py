import os
import time
import asyncio
from camoufox import DefaultAddons
from camoufox.async_api import AsyncCamoufox
from loguru import logger

# إعدادات التشخيص
DIAGNOSTIC_MODE = True
DIAGNOSTICS_DIR = "diagnostics"

# إعدادات التشغيل
URL = "https://pureprescriptions.com/checkout/"
SITEKEY = "0x4AAAAAAFcVrKHAij8dSduf"

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Lite Solver</title>
    <script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onloadTurnstileCallback" async="" defer=""></script>
</head>
<body>
    <!-- cf turnstile -->
    <p id="ip-display"></p>
</body>
</html>
"""

async def monitor_network(response):
    """مراقبة الاستجابات الشبكية لالتقاط لحظة إصدار cf_clearance"""
    if "challenge-platform" in response.url:
        try:
            headers = await response.all_headers()
            if "set-cookie" in headers and "cf_clearance" in headers["set-cookie"]:
                logger.success("[NETWORK] تم التقاط استجابة تحتوي على Set-Cookie: cf_clearance")
        except Exception:
            pass

async def main():
    start_time = time.time()
    logger.info("بدء تشغيل المتصفح (Camoufox)...")
    
    # إعداد مجلد التشخيص
    if DIAGNOSTIC_MODE:
        os.makedirs(DIAGNOSTICS_DIR, exist_ok=True)

    # 1. تشغيل Camoufox مرة واحدة (تم التعديل إلى headless=True للبيئات السحابية)
    camoufox = AsyncCamoufox(
        headless=True, 
        exclude_addons=[DefaultAddons.UBO],
        args=["--no-sandbox", "--disable-dev-shm-usage"]
    )
    
    try:
        browser = await camoufox.start()
    except Exception as e:
        logger.error(f"فشل تشغيل المتصفح: {e}")
        return

    # 2. إنشاء سياق وصفحة واحدة
    context = await browser.new_context()
    page = await context.new_page()
    
    # تسجيل مراقب الشبكة
    page.on("response", monitor_network)
    
    try:
        # 3. إنشاء الواجهة الاصطناعية
        logger.info("جاري إعداد الواجهة الاصطناعية...")
        url_with_slash = URL + "/" if not URL.endswith("/") else URL
        turnstile_div = f'<div class="cf-turnstile" style="background: white;" data-sitekey="{SITEKEY}"></div>'
        page_data = HTML_TEMPLATE.replace("<!-- cf turnstile -->", turnstile_div)
        
        # اعتراض التنقل وتقديم الصفحة الاصطناعية
        await page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        await page.goto(url_with_slash)
        await page.eval_on_selector("//div[@class='cf-turnstile']", "el => el.style.width = '70px'")
        
        # لقطة شاشة بعد تحميل الواجهة
        if DIAGNOSTIC_MODE:
            await page.screenshot(path=os.path.join(DIAGNOSTICS_DIR, "01_ui_loaded.png"))
            logger.info(f"[DIAGNOSTIC] تم حفظ لقطة شاشة الواجهة. (الوقت: {round(time.time() - start_time, 2)}ث)")

        logger.info("بدء إدارة التحقق...")
        token_found = False
        
        # 4. إدارة التحقق (محاولات النقر)
        for attempt in range(30):
            try:
                turnstile_check = await page.input_value("[name=cf-turnstile-response]", timeout=400)
                if turnstile_check == "":
                    await page.locator("//div[@class='cf-turnstile']").click(timeout=400)
                    await asyncio.sleep(0.2)
                else:
                    elapsed = round(time.time() - start_time, 2)
                    logger.success(f"تم العثور على التوكن بنجاح بعد {attempt + 1} محاولات. (الوقت: {elapsed}ث)")
                    token_found = True
                    break
            except Exception:
                pass

        if not token_found:
            logger.error(f"فشل في العثور على التوكن بعد انتهاء المحاولات. (الوقت: {round(time.time() - start_time, 2)}ث)")
        
        # 5. مراقبة حالة الجلسة وإصدار cf_clearance
        logger.info("بدء مرحلة المراقبة (10 ثوانٍ)...")
        clearance_found = False
        for _ in range(10):
            cookies = await context.cookies()
            # البحث عن الكوكي دون طباعة قيمته
            if any(c['name'] == 'cf_clearance' for c in cookies):
                logger.success("[COOKIE] تم تأكيد وجود cf_clearance مخزن في BrowserContext.")
                clearance_found = True
                break
            await asyncio.sleep(1)
            
        if not clearance_found:
            logger.warning("[COOKIE] لم يتم العثور على cf_clearance في الكوكيز حتى الآن.")
            
        # لقطة شاشة عند انتهاء الاختبار (نجاح أو فشل)
        if DIAGNOSTIC_MODE:
            await page.screenshot(path=os.path.join(DIAGNOSTICS_DIR, "02_test_finished.png"))
            logger.info(f"[DIAGNOSTIC] تم حفظ لقطة شاشة نهاية الاختبار. (الوقت: {round(time.time() - start_time, 2)}ث)")

    except Exception as e:
        logger.error(f"حدث خطأ غير متوقع أثناء التشغيل: {e}")
        if DIAGNOSTIC_MODE and 'page' in locals() and not page.is_closed():
            try:
                await page.screenshot(path=os.path.join(DIAGNOSTICS_DIR, "error_screenshot.png"))
                logger.info("[DIAGNOSTIC] تم حفظ لقطة شاشة للخطأ.")
            except:
                pass

    logger.info("انتهت العمليات. المتصفح مفتوح الآن (في الخلفية). اضغط Ctrl+C لإغلاقه.")
    
    # 6. إبقاء المتصفح مفتوحاً حتى يغلقه المستخدم يدوياً (عبر Ctrl+C)
    try:
        while not page.is_closed():
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        pass
    except KeyboardInterrupt:
        logger.info("تم استلام إشارة إغلاق يدوي (Ctrl+C).")
    finally:
        elapsed_total = round(time.time() - start_time, 2)
        logger.info(f"إجمالي وقت الجلسة: {elapsed_total} ثانية. إنهاء البرنامج.")
        
        # تنظيف آمن
        try:
            await browser.close()
            await camoufox.stop()
        except:
            pass

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
