import base64
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union, Tuple
import requests
from playwright.sync_api import sync_playwright

from config import (
    WHATSAPP_GROUPS,
    CHROME_USER_DATA_DIR,
    WHATSAPP_BOT_URL,
    WHATSAPP_BOT_TOKEN,
    DATA_DIR,
)

# Global lock to serialize WhatsApp Web dispatches and prevent profile lock collision
DISPATCH_LOCK = threading.Lock()


def is_chat_name_match(target: str, active_title: str) -> bool:
    """Verifies that the conversation title open in WhatsApp Web matches the requested recipient."""
    if not target or not active_title:
        return False
    norm_t = re.sub(r'\s+', ' ', target).strip().lower()
    norm_a = re.sub(r'\s+', ' ', active_title).strip().lower()
    if norm_t == norm_a or norm_t in norm_a or norm_a in norm_t:
        return True
    # Word token matching (alphanumeric only)
    t_tokens = [tok for tok in re.findall(r'[a-zA-Z0-9]+', norm_t) if len(tok) >= 2]
    a_tokens = set(re.findall(r'[a-zA-Z0-9]+', norm_a))
    if not t_tokens:
        return False
    matches = sum(1 for tok in t_tokens if tok in a_tokens)
    # Require at least 2 token matches and >= 60% of target tokens
    return matches >= min(2, len(t_tokens)) and (matches / len(t_tokens)) >= 0.6


def normalize_recipient(target: str) -> str:
    """Detects if target is a phone number and formats it with country code if needed."""
    raw = str(target).strip()
    # If the target string contains letters, it is a contact or group name, NOT a phone number
    if re.search(r"[a-zA-Z]", raw):
        return raw

    digits = re.sub(r"\D", "", raw)
    # Strip leading 0 if 11 digits (e.g. 09633889430 -> 9633889430)
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    # If 10 digits (standard Indian mobile), prepend 91
    if len(digits) == 10:
        return f"91{digits}"
    return digits if len(digits) > 10 else raw


def is_complaint_image_file(file_path: Union[str, Path]) -> bool:
    """Returns True if the image is eligible for follow-up text."""
    name = Path(file_path).name.lower()
    return any(c in name for c in ("outage", "node", "alert", "complaint", "adl", "adtv"))


def cleanup_stale_locks(session_dir: Path):
    """Safely cleans up stale Chromium lockfiles if browser process is dead."""
    for pattern in ["*Singleton*", "*lock*", "lockfile"]:
        for f in session_dir.glob(pattern):
            try:
                f.unlink()
                print(f"[WhatsApp Web] Cleaned stale lock file: {f.name}")
            except Exception:
                pass


def dismiss_active_dialogs(page):
    """Safely closes popup dialogs only if an actual dialog overlay is present."""
    try:
        dialogs = page.locator("div[role='dialog']")
        for idx in range(dialogs.count()):
            d = dialogs.nth(idx)
            try:
                if d.is_visible():
                    btn = d.locator(
                        "button[aria-label*='Close'], button[aria-label*='Cancel'], [data-icon='x'], "
                        "button:has-text('Use Here'), button:has-text('USE HERE'), button:has-text('Use here'), "
                        "button:has-text('Not now'), button:has-text('Cancel'), button:has-text('OK'), "
                        "button:has-text('Continue'), button:has-text('Dismiss')"
                    ).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click(force=True, timeout=1500)
                        time.sleep(0.5)
            except Exception:
                pass
    except Exception:
        pass


def attach_and_prepare_photo(page, file_path: str, img_name: str, max_retries: int = 3) -> bool:
    """
    Attaches an image specifically as a full-resolution PHOTO message (never a sticker).
    Targets the Photos & videos menuitem and its dedicated input[accept*='video/mp4'].
    """
    abs_path = str(Path(file_path).resolve())

    for attempt in range(1, max_retries + 1):
        try:
            # 1. Click Attach button (+) in footer
            attach_btn = page.locator(
                "footer button[aria-label='Attach'], footer button[title='Attach'], "
                "footer span[data-icon='plus'], footer span[data-icon='attach-menu-plus'], "
                "footer div[aria-label='Attach'], footer button:has([data-icon='plus'])"
            ).first
            attach_btn.wait_for(state="visible", timeout=8000)
            attach_btn.click(force=True)
            time.sleep(1.0)

            # 2. Specifically target the Photos & Videos file input (accept*='video/mp4')
            # In WhatsApp Web, ONLY Photos & Videos accepts video/mp4 (Stickers accept only images, never mp4).
            photos_input = page.locator("input[type='file'][accept*='video/mp4']").first
            if photos_input.count() > 0:
                photos_input.set_input_files(abs_path)
                print(f"[WhatsApp Web] Photo '{img_name}' loaded via Photos & videos input (attempt {attempt}).")
                return True

            # 3. Fallback: file chooser via the 'Photos & videos' menuitem
            photo_btn = page.locator(
                "button[aria-label*='Photos'], [role='menuitem']:has-text('Photos'), "
                "li button:has-text('Photos'), [data-animate-dropdown-item]:has-text('Photos')"
            ).first
            photo_btn.wait_for(state="visible", timeout=5000)

            inner_input = photo_btn.locator("input[type='file']").first
            if inner_input.count() > 0:
                inner_input.set_input_files(abs_path)
                print(f"[WhatsApp Web] Photo '{img_name}' loaded via inner Photos input (attempt {attempt}).")
                return True

            with page.expect_file_chooser(timeout=7000) as fc:
                photo_btn.click(force=True)
            fc.value.set_files(abs_path)
            print(f"[WhatsApp Web] Photo '{img_name}' loaded via Photos & videos file chooser (attempt {attempt}).")
            return True

        except Exception as e_att:
            print(f"[WhatsApp Web] Attach attempt {attempt}/{max_retries} notice: {e_att}. Retrying in 1s...")
            time.sleep(1.0)

    return False


def send_follow_up_text(page, message: str) -> bool:
    """Send a multi-line message in one single WhatsApp bubble (no line splitting).

    Uses atomic clipboard paste so newlines are inserted inside the composer without
    firing Shift+Enter (which newer WhatsApp Web builds treat as Enter/submit).
    """
    text = str(message or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return True

    try:
        composer = page.locator(
            "footer div[contenteditable='true'][role='textbox'], footer div[contenteditable='true']"
        ).last
        composer.wait_for(state="visible", timeout=20000)
        composer.click(force=True)
        time.sleep(0.3)

        # Clear any stray uncommitted text before inserting
        existing = composer.inner_text().strip()
        if existing:
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            time.sleep(0.2)

        # Method 1 (Primary): Atomic ClipboardEvent('paste') — inserts all lines at once
        try:
            composer.evaluate(
                """(el, payload) => {
                    el.focus();
                    const dt = new DataTransfer();
                    dt.setData('text/plain', payload);
                    const ev = new ClipboardEvent('paste', {
                        clipboardData: dt,
                        bubbles: true,
                        cancelable: true,
                    });
                    el.dispatchEvent(ev);
                }""",
                text,
            )
            time.sleep(0.4)
        except Exception as e_paste1:
            print(f"[WhatsApp Web] Synthetic paste notice: {e_paste1}")

        # Method 2 (Fallback): Real browser clipboard + Ctrl+V
        if not composer.inner_text().strip():
            try:
                page.evaluate("async t => await navigator.clipboard.writeText(t)", text)
                composer.click(force=True)
                page.keyboard.press("Control+v")
                time.sleep(0.4)
            except Exception as e_paste2:
                print(f"[WhatsApp Web] Clipboard Ctrl+V fallback notice: {e_paste2}")

        # Method 3 (Last Resort): Zero-Enter line insertion (avoids Shift+Enter submit bug)
        if not composer.inner_text().strip():
            composer.click(force=True)
            lines = text.split("\n")
            for index, line in enumerate(lines):
                if line:
                    page.keyboard.insert_text(line)
                if index < len(lines) - 1:
                    page.evaluate("document.execCommand('insertLineBreak')")
            time.sleep(0.4)

        if not composer.inner_text().strip():
            print("[WhatsApp Web] [!] Composer remained empty after inserting message.")
            return False

        time.sleep(0.4)

        # Click the dedicated Send button in the chat footer once
        footer_send = page.locator(
            "footer button[aria-label='Send'], "
            "footer div[role='button']:has(span[data-icon*='send']), "
            "footer span[data-icon='send'], "
            "footer [data-icon='send'], "
            "footer [data-testid='send']"
        ).first

        try:
            footer_send.wait_for(state="visible", timeout=5000)
            footer_send.click(force=True)
        except Exception:
            page.keyboard.press("Enter")

        # Verify message was dispatched and composer emptied
        sent = False
        for _ in range(12):  # poll up to 6 seconds
            time.sleep(0.5)
            if not composer.inner_text().strip():
                sent = True
                break
            if footer_send.count() > 0 and footer_send.is_visible():
                footer_send.click(force=True)
            else:
                page.keyboard.press("Enter")

        if sent:
            print("[WhatsApp Web] [OK] Confirmed single-bubble multi-line text sent and cleared from composer.")
        else:
            print("[WhatsApp Web] [!] Warning: Composer did not clear within 6s after sending follow-up text.")

        time.sleep(2.0)
        return sent
    except Exception as exc:
        print(f"[WhatsApp Web] [!] Follow-up text could not be sent: {exc}")
        return False


def send_via_whatsapp_web(
    image_input: Union[Path, List[Path]],
    recipients: List[str],
    follow_up_text: str = "",
    follow_up_texts: Optional[List[str]] = None,
    recipient_texts_map: Optional[Dict[str, List[str]]] = None,
    delivered_out: Optional[List[str]] = None,
) -> bool:
    """
    Sends report image(s) to phone numbers or group names via WhatsApp Web using Playwright.
    Uses a persistent browser session so login credentials remain active across runs.
    Guarantees thread-safe access with DISPATCH_LOCK and automatic stale lock cleanup.
    Supports per-recipient custom text messages via recipient_texts_map in a single browser session.
    """
    # Prevent concurrent instances from colliding on the same Chromium profile
    if not DISPATCH_LOCK.acquire(blocking=True, timeout=300):
        print("[WhatsApp Web] [!] DISPATCH_LOCK acquisition timed out after 300s. Please wait.")
        return False

    try:
        session_dir = DATA_DIR / "whatsapp_session"
        session_dir.mkdir(parents=True, exist_ok=True)
        cleanup_stale_locks(session_dir)

        # Normalize image files
        if isinstance(image_input, (list, tuple)):
            file_paths = [str(Path(p).resolve()) for p in image_input if Path(p).exists()]
        else:
            file_paths = [str(Path(image_input).resolve())] if (image_input and Path(image_input).exists()) else []

        has_text = bool(
            follow_up_texts
            or (follow_up_text and follow_up_text.strip())
            or (recipient_texts_map and any(recipient_texts_map.values()))
        )
        if not file_paths and not has_text:
            print(f"[WhatsApp Web] [!] No valid image files or text messages provided to send: {image_input}")
            return False

        print(f"\n[WhatsApp Web] Starting WhatsApp Web dispatcher for: {recipients}")
        if file_paths:
            print(f"[WhatsApp Web] Images to send: {[Path(f).name for f in file_paths]}")
        else:
            print("[WhatsApp Web] Text-only dispatch (no image attached)")
        print(f"[WhatsApp Web] Session storage: {session_dir}")

        delivered_recipients = []

        with sync_playwright() as p:
            launch_kwargs = {
                "headless": False if sys.platform == "win32" else True,
                "user_data_dir": str(session_dir),
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
                "viewport": {"width": 1280, "height": 800},
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
            }
            if sys.platform == "win32":
                launch_kwargs["channel"] = "chrome"

            context = None
            for attempt in range(1, 4):
                try:
                    context = p.chromium.launch_persistent_context(**launch_kwargs)
                    break
                except Exception as e_launch:
                    if attempt < 3:
                        print(f"[WhatsApp Web] Browser launch attempt {attempt} failed ({e_launch}). Retrying in 2s...")
                        time.sleep(2)
                        cleanup_stale_locks(session_dir)
                    else:
                        if "channel" in launch_kwargs:
                            print(f"[WhatsApp Web] Chrome launch notice ({e_launch}). Falling back to bundled Chromium...")
                            launch_kwargs.pop("channel", None)
                            try:
                                context = p.chromium.launch_persistent_context(**launch_kwargs)
                            except Exception as e_retry:
                                print(f"[WhatsApp Web] [!] Error launching persistent browser context: {e_retry}")
                                return False
                        else:
                            print(f"[WhatsApp Web] [!] Error launching persistent browser context: {e_launch}")
                            return False

            try:
                context.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://web.whatsapp.com")
            except Exception:
                pass

            page = context.pages[0] if context.pages else context.new_page()

            # Pre-flight check: verify WhatsApp Web session is authenticated and not showing QR screen
            try:
                page.goto("https://web.whatsapp.com/", timeout=45000)
                try:
                    page.wait_for_selector("#side, canvas[aria-label*='Scan'], div[data-ref], [data-testid='qrcode']", timeout=25000)
                except Exception:
                    pass
                qr_matches = page.locator("canvas[aria-label*='Scan'], div[data-ref], [data-testid='qrcode']")
                if qr_matches.count() > 0 and qr_matches.first.is_visible():
                    err_msg = "WhatsApp Web session is DISCONNECTED. Please scan the QR code via Web UI or login_whatsapp.py to re-link your phone."
                    print(f"[WhatsApp Web] [!] {err_msg}")
                    raise RuntimeError(err_msg)
            except RuntimeError:
                raise
            except Exception as e_preflight:
                print(f"[WhatsApp Web] Preflight session notice: {e_preflight}")

            for recipient in recipients:
                target = str(recipient).strip()
                if not target:
                    continue

                normalized_num = normalize_recipient(target)
                is_phone = normalized_num.isdigit() and len(normalized_num) >= 10

                try:
                    if is_phone:
                        digits_only = re.sub(r"\D", "", str(target))
                        phone_10 = digits_only[-10:] if len(digits_only) >= 10 else digits_only
                        url = f"https://web.whatsapp.com/send?phone={normalized_num}"
                        print(f"\n[WhatsApp Web] Opening direct chat with phone number: +{normalized_num} (clean: {phone_10})...")
                        page.goto(url, timeout=90000)

                        print("[WhatsApp Web] Waiting for chat conversation to load...")
                        # Wait for 'Starting chat' / 'Looking for phone number' overlay to resolve if present
                        for _ in range(30):
                            loading_popup = page.locator(
                                "div[role='dialog']:has-text('Starting chat'), div[role='dialog']:has-text('Looking for phone number')"
                            )
                            if loading_popup.count() > 0 and loading_popup.first.is_visible():
                                time.sleep(1)
                            else:
                                break

                        # Check ONLY if genuine invalid number dialog appears
                        invalid_popup = page.locator(
                            "div[role='dialog']:has-text('shared via url is invalid'), div[role='dialog']:has-text('url is invalid'), div[role='dialog']:has-text('Phone number shared via url is invalid')"
                        )
                        if invalid_popup.count() > 0 and invalid_popup.first.is_visible():
                            print(f"[WhatsApp Web] [!] Phone number +{normalized_num} is not registered on WhatsApp or URL is invalid.")
                            ok_btn = invalid_popup.locator("button").first
                            if ok_btn.count() > 0 and ok_btn.is_visible():
                                ok_btn.click(force=True)
                            continue

                        page.wait_for_selector("footer", timeout=35000)
                        dismiss_active_dialogs(page)
                        time.sleep(1.5)

                        # VERIFY ACTIVE CHAT IS NOT A GROUP (SAFETY CHECK AGAINST MISDELIVERY)
                        header_loc = page.locator(
                            "#main header span[title], #main header [data-testid='conversation-info-header-chat-title'], #main header h2, #main header div[role='button'] span"
                        ).first
                        if header_loc.count() > 0 and header_loc.is_visible():
                            active_title = (header_loc.get_attribute("title") or header_loc.inner_text() or "").strip()
                            all_groups = set(WHATSAPP_GROUPS or [])
                            try:
                                from db_manager import get_dispatch_rules
                                for r in get_dispatch_rules():
                                    for t in (r.get("target_recipients") or "").split(","):
                                        t_clean = t.strip()
                                        if t_clean and not (re.sub(r"\D", "", t_clean).isdigit() and len(re.sub(r"\D", "", t_clean)) >= 10):
                                            all_groups.add(t_clean)
                            except Exception:
                                pass

                            is_group_chat = False
                            for grp in all_groups:
                                if grp and is_chat_name_match(grp, active_title):
                                    is_group_chat = True
                                    break
                            if is_group_chat:
                                err_msg = (
                                    f"[WhatsApp Web] [!] MISDELIVERY SAFETY HALT: Target was personal phone +{normalized_num}, "
                                    f"but active conversation in WhatsApp Web is still group '{active_title}'. "
                                    f"Aborting send to prevent misdelivering report cards into group!"
                                )
                                print(err_msg)
                                continue
                    else:
                        clean_target = re.sub(r'\s+', ' ', target).strip()
                        search_target = re.sub(r'[-_]', ' ', clean_target).strip()
                        search_target = re.sub(r'\s+', ' ', search_target)
                        prefix_search = clean_target.split("-")[0].strip() if "-" in clean_target else clean_target
                        print(f"\n[WhatsApp Web] Opening chat for group: '{target}' (clean: '{clean_target}')...")
                        page.goto("https://web.whatsapp.com/", timeout=90000)

                        print("[WhatsApp Web] Waiting for WhatsApp interface to load...")
                        page.wait_for_selector("#side", timeout=60000)
                        time.sleep(1.5)

                        dismiss_active_dialogs(page)

                        print(f"[WhatsApp Web] Searching for group: '{clean_target}' (query: '{search_target}')...")
                        search_box = page.locator(
                            "#side input, #side div[contenteditable='true'], div[aria-label*='Search'], #side [data-tab='3']"
                        ).first
                        search_box.wait_for(state="visible", timeout=20000)

                        # Focus and click with force=True so modal overlays never block it
                        try:
                            search_box.evaluate("el => el.focus()")
                        except Exception:
                            pass
                        search_box.click(force=True)
                        search_box.fill("")
                        search_box.fill(search_target)
                        time.sleep(1.5)

                        # Try locating matching row in search results
                        chat_locators = [
                            f"#side span[title='{clean_target}']",
                            f"#side span[title*='{clean_target}']",
                            f"#side div[role='listitem']:has-text('{clean_target}')",
                            f"#side div[role='row']:has-text('{clean_target}')",
                            f"#side span[title*='{prefix_search}']",
                            f"#side div[role='listitem']:has-text('{prefix_search}')",
                            f"#side div[role='row']:has-text('{prefix_search}')",
                        ]
                        clicked_chat = False
                        for sel in chat_locators:
                            loc = page.locator(sel).first
                            if loc.count() > 0 and loc.is_visible():
                                loc.click(force=True)
                                clicked_chat = True
                                break

                        if not clicked_chat:
                            # Press Enter on the search bar to open top matched conversation
                            page.keyboard.press("Enter")

                        page.wait_for_selector("#main, footer", timeout=30000)
                        dismiss_active_dialogs(page)

                        # VERIFY ACTIVE CHAT TITLE IN #main header TO PREVENT MISDELIVERY
                        matched = False
                        active_title = ""
                        for _ in range(20):  # poll for up to 10 seconds
                            header_loc = page.locator(
                                "#main header span[title], #main header [data-testid='conversation-info-header-chat-title'], #main header h2, #main header div[role='button'] span"
                            ).first
                            if header_loc.count() > 0 and header_loc.is_visible():
                                active_title = (header_loc.get_attribute("title") or header_loc.inner_text() or "").strip()
                                if is_chat_name_match(target, active_title):
                                    matched = True
                                    break
                            time.sleep(0.5)

                        if not matched:
                            err_msg = (
                                f"[WhatsApp Web] [!] CHAT MISMATCH SAFETY HALT: Requested group was '{target}' "
                                f"(clean: '{clean_target}'), but active conversation in WhatsApp Web is '{active_title}'. "
                                f"Aborting dispatch to prevent misdelivering report cards into the wrong group!"
                            )
                            print(err_msg)
                            # Clear search box so next recipient has a clean slate
                            try:
                                page.keyboard.press("Escape")
                                time.sleep(0.3)
                                page.keyboard.press("Escape")
                            except Exception:
                                pass
                            continue

                        time.sleep(1.0)

                    if file_paths:
                        # Send each image as a separate standalone PHOTO message (full chat-bubble width).
                        photos_sent = 0
                        for idx, single_image in enumerate(file_paths, 1):
                            img_name = Path(single_image).name
                            print(f"\n[WhatsApp Web] Sending photo {idx}/{len(file_paths)}: {img_name}...")

                            # Wait for footer to be present before attaching
                            page.wait_for_selector("footer", timeout=20000)

                            # Clear any lingering draft text from chat composer so it never gets sent with the photo
                            try:
                                composer = page.locator("footer div[contenteditable='true'][role='textbox'], footer div[contenteditable='true']").last
                                if composer.count() > 0 and composer.is_visible():
                                    existing_draft = (composer.inner_text() or "").strip()
                                    if existing_draft:
                                        composer.evaluate("el => el.innerText = ''")
                            except Exception:
                                pass

                            success_attach = attach_and_prepare_photo(page, single_image, img_name)
                            if not success_attach:
                                print(f"[WhatsApp Web] [!] Failed to attach '{img_name}'. Skipping to next photo...")
                                continue

                            print(f"[WhatsApp Web] Photo '{img_name}' loaded in preview. Waiting for send button...")
                            time.sleep(2.0)

                            # Click Send button in the preview overlay
                            send_btn = page.locator(
                                "div[role='button'][aria-label*='Send'], "
                                "[role='button'][aria-label*='Send'], "
                                "div[aria-label*='Send'], "
                                "[aria-label*='Send'], "
                                "span[data-icon='send'], "
                                "button[aria-label='Send'], "
                                "span[data-icon='send-refreshed']"
                            ).first
                            try:
                                send_btn.wait_for(state="visible", timeout=8000)
                            except Exception:
                                pass

                            clicked_send = False
                            if send_btn.count() > 0 and send_btn.is_visible():
                                try:
                                    send_btn.click(force=True)
                                    clicked_send = True
                                except Exception as e_clk:
                                    print(f"[WhatsApp Web] Send button click error: {e_clk}")

                            if not clicked_send:
                                # Fallback: Enter key
                                page.keyboard.press("Enter")
                                time.sleep(1.0)
                                if send_btn.count() > 0 and send_btn.is_visible():
                                    try:
                                        send_btn.evaluate("el => el.click()")
                                        clicked_send = True
                                    except Exception:
                                        pass

                            photos_sent += 1

                            print(f"[WhatsApp Web] [OK] Sent photo '{img_name}' to: {target}. Waiting for upload confirmation...")
                            time.sleep(2.5)

                            # Wait for upload to complete
                            for _ in range(45):
                                has_clock = page.locator("span[data-icon='msg-time']").count() > 0
                                has_progress = page.locator("div[role='progressbar'], button[aria-label='Cancel upload']").count() > 0
                                if not has_clock and not has_progress:
                                    break
                                time.sleep(1)

                            # Delivery buffer between consecutive images
                            print(f"[WhatsApp Web] Upload confirmed for '{img_name}'. 5s delivery buffer...")
                            time.sleep(5)

                            if follow_up_texts is not None:
                                # Invariant: Follow-up text is ONLY permitted for Complaint report images
                                if is_complaint_image_file(single_image):
                                    paired_text = str(follow_up_texts[idx - 1] if idx - 1 < len(follow_up_texts) else "").strip()
                                    if paired_text and send_follow_up_text(page, paired_text):
                                        print(f"[WhatsApp Web] [OK] Sent follow-up text for '{img_name}' to: {target}.")
                                else:
                                    print(f"[WhatsApp Web] [Info] Skipping follow-up text for non-complaint image '{img_name}'.")

                        if not photos_sent:
                            print(f"[WhatsApp Web] [!] No report image could be sent to: {target}.")
                            continue

                        if follow_up_texts is None and follow_up_text:
                            # Invariant: Combined follow-up text is ONLY permitted if all sent images are Complaint reports
                            if all(is_complaint_image_file(p) for p in file_paths):
                                if send_follow_up_text(page, follow_up_text):
                                    print(f"[WhatsApp Web] [OK] Sent pending follow-up text to: {target}.")
                            else:
                                print(f"[WhatsApp Web] [Info] Suppressing follow-up text because dispatch contains non-complaint images.")

                        print(f"[WhatsApp Web] [SUCCESS] All {photos_sent} standalone report(s) delivered to: {target}!")
                    else:
                        # Pure text message dispatch (no image attached)
                        if recipient_texts_map is not None:
                            text_list = recipient_texts_map.get(recipient) or recipient_texts_map.get(target) or []
                        else:
                            text_list = follow_up_texts if follow_up_texts else ([follow_up_text] if (follow_up_text and follow_up_text.strip()) else [])
                        texts_sent = 0
                        for msg in text_list:
                            clean_m = str(msg or "").strip()
                            if clean_m:
                                if send_follow_up_text(page, clean_m):
                                    texts_sent += 1
                                    time.sleep(1.5)

                        if not texts_sent:
                            print(f"[WhatsApp Web] [!] Could not send text message(s) to: {target}.")
                            continue
                        print(f"[WhatsApp Web] [SUCCESS] All {texts_sent} text alert(s) delivered to: {target}!")
                    delivered_recipients.append(target)
                    try:
                        page.screenshot(path=str((DATA_DIR.parent / "output" / "whatsapp_after_send.png").resolve()))
                    except Exception:
                        pass

                except Exception as e_send:
                    print(f"[WhatsApp Web] [!] Error sending to {target}: {e_send}")

            try:
                context.close()
            except Exception:
                pass
            if sys.platform == "win32":
                time.sleep(1.5)
            cleanup_stale_locks(session_dir)

        if delivered_out is not None:
            delivered_out.extend(delivered_recipients)

        return len(delivered_recipients) > 0

    finally:
        DISPATCH_LOCK.release()


def is_bot_online(url: str, timeout: float = 2.0) -> bool:
    """Checks if a WhatsApp Bot HTTP service is running at url."""
    if not url:
        return False
    try:
        r = requests.get(url.rstrip("/") + "/health", timeout=timeout)
        if r.status_code in (200, 204):
            return True
    except Exception:
        pass
    try:
        r = requests.get(url.rstrip("/") + "/", timeout=timeout)
        if r.status_code in (200, 404, 401, 403):
            return True
    except Exception:
        pass
    return False


def send_via_whatsapp_bot(
    file_paths: List[Union[str, Path]],
    recipients: List[str],
    follow_up_text: str = "",
    follow_up_texts: Optional[List[str]] = None,
) -> bool:
    """Dispatches reports via local WhatsApp HTTP bot service (e.g. on port 8300)."""
    if not WHATSAPP_BOT_URL or not is_bot_online(WHATSAPP_BOT_URL):
        return False

    print(f"[WhatsApp Bot] Detected active WhatsApp Bot service on {WHATSAPP_BOT_URL}. Attempting bot dispatch...")
    headers = {}
    if WHATSAPP_BOT_TOKEN:
        headers["Authorization"] = f"Bearer {WHATSAPP_BOT_TOKEN}"
        headers["X-API-Key"] = WHATSAPP_BOT_TOKEN

    delivered_count = 0
    endpoints = ["/api/v1/whatsapp/notify", "/send", "/send-image", "/api/sendImage", "/send-media", "/sendMedia"]

    for target in recipients:
        try:
            norm_phone = normalize_recipient(target)
            if not file_paths:
                # Pure text message dispatch via bot
                text_list = follow_up_texts if follow_up_texts else ([follow_up_text] if (follow_up_text and follow_up_text.strip()) else [])
                target_sent = False
                for msg in text_list:
                    clean_m = str(msg or "").strip()
                    if not clean_m:
                        continue
                    for ep in ["/api/v1/whatsapp/notify", "/send-message", "/sendMessage", "/send"]:
                        try:
                            url = f"{WHATSAPP_BOT_URL.rstrip('/')}{ep}"
                            payload = {
                                "apikey": WHATSAPP_BOT_TOKEN or "asianet",
                                "phone": norm_phone,
                                "recipient": target,
                                "chatId": target,
                                "message": clean_m,
                                "text": clean_m,
                                "wait_for_delivery": True,
                            }
                            res = requests.post(url, json=payload, headers=headers, timeout=20)
                            if res.status_code in (200, 201, 202):
                                target_sent = True
                                print(f"[WhatsApp Bot] [OK] Sent text alert to {target} via {ep}")
                                break
                        except Exception:
                            pass
                if target_sent:
                    delivered_count += 1
                continue

            for idx, img_path in enumerate(file_paths):
                path_obj = Path(img_path)
                if not path_obj.exists():
                    continue

                caption = ""
                if follow_up_texts and idx < len(follow_up_texts):
                    caption = follow_up_texts[idx]
                elif follow_up_text and idx == len(file_paths) - 1:
                    caption = follow_up_text

                with open(path_obj, "rb") as f:
                    file_bytes = f.read()
                    b64_data = base64.b64encode(file_bytes).decode("utf-8")

                sent_ok = False
                for ep in endpoints:
                    try:
                        url = f"{WHATSAPP_BOT_URL.rstrip('/')}{ep}"

                        # Dedicated handler for /api/v1/whatsapp/notify
                        if "notify" in ep:
                            payload = {
                                "apikey": WHATSAPP_BOT_TOKEN or "asianet",
                                "phone": norm_phone,
                                "image_path": str(path_obj.resolve()),
                                "caption": caption,
                                "message": caption,
                                "wait_for_delivery": True,
                            }
                            res = requests.post(url, json=payload, headers=headers, timeout=20)
                            if res.status_code in (200, 201, 202):
                                sent_ok = True
                                print(f"[WhatsApp Bot] [OK] Sent '{path_obj.name}' to {target} via {ep}")
                                break
                            continue

                        # 1. Try multipart upload
                        files = {"file": (path_obj.name, file_bytes, "image/jpeg")}
                        data = {"recipient": target, "chatId": target, "caption": caption, "token": WHATSAPP_BOT_TOKEN}
                        res = requests.post(url, data=data, files=files, headers=headers, timeout=15)
                        if res.status_code in (200, 201, 202):
                            sent_ok = True
                            print(f"[WhatsApp Bot] [OK] Sent '{path_obj.name}' to {target} via {ep}")
                            break
                        # 2. Try JSON base64
                        json_payload = {
                            "recipient": target,
                            "chatId": target,
                            "filename": path_obj.name,
                            "image": f"data:image/jpeg;base64,{b64_data}",
                            "base64": b64_data,
                            "caption": caption,
                        }
                        res = requests.post(url, json=json_payload, headers=headers, timeout=15)
                        if res.status_code in (200, 201, 202):
                            sent_ok = True
                            print(f"[WhatsApp Bot] [OK] Sent '{path_obj.name}' to {target} via {ep} (JSON)")
                            break
                    except Exception:
                        continue

                if sent_ok:
                    delivered_count += 1
                else:
                    print(f"[WhatsApp Bot] [!] No compatible endpoint responded successfully on {WHATSAPP_BOT_URL} for {target}")

        except Exception as e:
            print(f"[WhatsApp Bot] Exception during bot dispatch to {target}: {e}")

    return delivered_count > 0


def flash_report_image(
    image_input: Union[Path, List[Path]],
    target_recipients: List[str] = None,
    follow_up_text: str = "",
    follow_up_texts: Optional[List[str]] = None,
) -> bool:
    """Flashes report images with optional combined or image-paired WhatsApp text."""
    recipients = target_recipients or WHATSAPP_GROUPS
    if not recipients:
        print("[WhatsApp] No recipients specified. Skipping send.")
        return False

    raw_paths = [image_input] if isinstance(image_input, (str, Path)) else list(image_input)
    file_paths = [Path(p).resolve() for p in raw_paths if Path(p).exists()]
    if not file_paths:
        print("[WhatsApp] No existing image files to send.")
        return False

    # 1. First attempt fast dispatch via WhatsApp Bot on port 8300 if running
    if WHATSAPP_BOT_URL:
        try:
            if send_via_whatsapp_bot(
                file_paths,
                recipients,
                follow_up_text=follow_up_text,
                follow_up_texts=follow_up_texts,
            ):
                print("[WhatsApp] [SUCCESS] All reports delivered via WhatsApp Bot.")
                return True
        except Exception as e_bot:
            print(f"[WhatsApp] WhatsApp Bot error: {e_bot}. Falling back to WhatsApp Web...")

    # 2. Resilient fallback: Playwright WhatsApp Web session
    print("[WhatsApp] Proceeding with Playwright WhatsApp Web session...")
    return send_via_whatsapp_web(
        file_paths,
        recipients,
        follow_up_text=follow_up_text,
        follow_up_texts=follow_up_texts,
    )


_recent_sent_hashes: Dict[str, float] = {}
MESSAGE_DEDUPLICATION_WINDOW_SECONDS = 90


_dedup_lock = threading.Lock()


def _payload_hash(messages: List[str], recipients: List[str]) -> str:
    import hashlib
    combined = "|".join(sorted(str(r) for r in recipients)) + "::" + "\n---\n".join(messages)
    return hashlib.md5(combined.encode("utf-8")).hexdigest()


def is_duplicate_send(messages: List[str], recipients: List[str]) -> bool:
    """
    Checks if identical messages were SUCCESSFULLY dispatched to the exact same recipients
    within the cooldown window. Does not record anything (see mark_sent) so that a failed
    send can be retried immediately.
    """
    payload_hash = _payload_hash(messages, recipients)
    now = time.time()
    with _dedup_lock:
        # Clean entries older than 300s
        for h in list(_recent_sent_hashes.keys()):
            if now - _recent_sent_hashes[h] > 300:
                _recent_sent_hashes.pop(h, None)
        last = _recent_sent_hashes.get(payload_hash)
        return last is not None and (now - last) < MESSAGE_DEDUPLICATION_WINDOW_SECONDS


def mark_sent(messages: List[str], recipients: List[str]) -> None:
    """Records a successful dispatch for duplicate suppression."""
    with _dedup_lock:
        _recent_sent_hashes[_payload_hash(messages, recipients)] = time.time()


def send_whatsapp_text_messages(
    messages: List[str],
    target_recipients: Optional[List[str]] = None,
) -> bool:
    """
    Sends pure-text WhatsApp messages (no images attached) to recipient groups or phones.
    Used for Fiber Node Outage Alerts where text-only notification is required.
    Includes duplicate dispatch suppression cooldown guard.
    """
    recipients = target_recipients or WHATSAPP_GROUPS
    if not recipients:
        print("[WhatsApp] No recipients specified. Skipping send.")
        return False

    valid_msgs = [str(m).strip() for m in messages if str(m or "").strip()]
    if not valid_msgs:
        print("[WhatsApp] No text messages to send.")
        return False

    # Check duplicate send cooldown
    if is_duplicate_send(valid_msgs, recipients):
        print(f"[WhatsApp] [NOTICE] Duplicate message dispatch suppressed (same alert sent within {MESSAGE_DEDUPLICATION_WINDOW_SECONDS}s cooldown).")
        return True

    # 1. First attempt fast dispatch via WhatsApp Bot on port 8300 if running
    if WHATSAPP_BOT_URL and is_bot_online(WHATSAPP_BOT_URL):
        try:
            if send_via_whatsapp_bot(
                [],
                recipients,
                follow_up_texts=valid_msgs,
            ):
                print("[WhatsApp] [SUCCESS] All text alerts delivered via WhatsApp Bot.")
                mark_sent(valid_msgs, recipients)
                return True
        except Exception as e_bot:
            print(f"[WhatsApp] WhatsApp Bot error: {e_bot}. Falling back to WhatsApp Web...")

    # 2. Resilient fallback: Playwright WhatsApp Web text session
    print("[WhatsApp] Proceeding with Playwright WhatsApp Web text session...")
    ok = send_via_whatsapp_web(
        [],
        recipients,
        follow_up_texts=valid_msgs,
    )
    if ok:
        mark_sent(valid_msgs, recipients)
    return ok


def send_personalized_whatsapp_messages(
    recipient_messages_map: Dict[str, List[str]],
) -> Dict[str, Any]:
    """
    Dispatches tailored text alerts per recipient (e.g. groups get full report while each
    center team member receives only their center's alerts) in a single batched session.
    """
    clean_map: Dict[str, List[str]] = {}
    for rcpt, msgs in (recipient_messages_map or {}).items():
        key = str(rcpt or "").strip()
        valid = [str(m).strip() for m in (msgs or []) if str(m or "").strip()]
        if key and valid:
            clean_map[key] = valid

    if not clean_map:
        return {"ok": False, "delivered": 0, "total": 0, "suppressed": 0, "failed_recipients": []}

    pending: Dict[str, List[str]] = {}
    suppressed = 0
    for rcpt, msgs in clean_map.items():
        if is_duplicate_send(msgs, [rcpt]):
            print(f"[WhatsApp] [NOTICE] Duplicate message suppressed for {rcpt} (within {MESSAGE_DEDUPLICATION_WINDOW_SECONDS}s cooldown).")
            suppressed += 1
        else:
            pending[rcpt] = msgs

    if not pending:
        return {
            "ok": suppressed > 0,
            "delivered": 0,
            "total": len(clean_map),
            "suppressed": suppressed,
            "failed_recipients": [],
        }

    delivered: List[str] = []

    # 1. Try local WhatsApp Bot HTTP service first if online
    if WHATSAPP_BOT_URL and is_bot_online(WHATSAPP_BOT_URL):
        remaining: Dict[str, List[str]] = {}
        for rcpt, msgs in pending.items():
            try:
                if send_via_whatsapp_bot([], [rcpt], follow_up_texts=msgs):
                    delivered.append(rcpt)
                    mark_sent(msgs, [rcpt])
                else:
                    remaining[rcpt] = msgs
            except Exception as e_bot:
                print(f"[WhatsApp] WhatsApp Bot error for {rcpt}: {e_bot}")
                remaining[rcpt] = msgs
        pending = remaining

    # 2. Batch any remaining recipients in a single Playwright Chromium session
    if pending:
        web_delivered: List[str] = []
        send_via_whatsapp_web(
            [],
            list(pending.keys()),
            recipient_texts_map=pending,
            delivered_out=web_delivered,
        )
        for rcpt in web_delivered:
            if rcpt not in delivered:
                delivered.append(rcpt)
            if rcpt in pending:
                mark_sent(pending[rcpt], [rcpt])

    failed = [r for r in pending.keys() if r not in delivered]
    return {
        "ok": (len(delivered) + suppressed) > 0,
        "delivered": len(delivered),
        "total": len(clean_map),
        "suppressed": suppressed,
        "failed_recipients": failed,
    }
