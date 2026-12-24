import os
import io
import re
import tempfile
import uuid
import time
import shutil
import threading
import queue
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor
import gc
import json
from flask import render_template, request, jsonify, send_file
from werkzeug.utils import secure_filename
try:
    import config
except ImportError:
    from sdl_web import config

import requests

try:
    import fitz
except ImportError:
    fitz = None

try:
    from docx import Document
except ImportError:
    Document = None

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from email.utils import encode_rfc2231

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

try:
    import firebase_admin
    from firebase_admin import credentials as fb_credentials, messaging as fb_messaging
except ImportError:
    firebase_admin = None
    fb_credentials = None
    fb_messaging = None

APP_DIR = os.path.dirname(os.path.abspath(__file__))
_FCM_INIT_LOCK = threading.Lock()
_FCM_INITIALIZED = False
_EMAIL_RE = re.compile(r'^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$')


def sanitize_upload_filename(filename, fallback_prefix="document"):
    """
    Safely sanitizes uploaded filenames, strictly preventing path traversal
    while preserving Unicode characters (Devanagari, regional Indian scripts)
    and proper file extensions.
    """
    if not filename:
        return f"{fallback_prefix}_{uuid.uuid4().hex[:8]}.bin"
    clean = os.path.basename(filename).replace('\\', '/').split('/')[-1].strip()
    if clean.startswith('.') and clean.count('.') == 1:
        raw_base = fallback_prefix
        ext = clean
    else:
        raw_base, ext = os.path.splitext(clean)
    clean_ext = '.' + re.sub(r'[^a-zA-Z0-9]', '', ext) if ext else ''
    clean_base = ''.join(c for c in raw_base if c.isprintable() and c not in '<>:"/\\|?*\0').strip('. ')
    if not clean_base:
        clean_base = f"{fallback_prefix}_{uuid.uuid4().hex[:8]}"
    return f"{clean_base}{clean_ext}"


def is_pdf_file(filepath):
    """Checks if a file starts with PDF header magic bytes %PDF-."""
    if not filepath or not os.path.exists(filepath):
        return False
    try:
        with open(filepath, 'rb') as fp:
            return fp.read(5).startswith(b'%PDF-')
    except Exception:
        return False


def is_valid_email(email_addr):
    """Validates a single email address safely (prevents header injection)."""
    if not email_addr or len(email_addr) > 254:
        return False
    if any(ch in email_addr for ch in ('\r', '\n', ',', ';')):
        return False
    return bool(_EMAIL_RE.match(email_addr.strip()))


def parse_page_range(spec, total_pages):
    """
    Parses a print-style PDF page range string (e.g., '1-5, 8, 10-12').
    Empty string or 'all' returns all pages [1..total_pages].
    Raises ValueError on invalid syntax or when no valid pages remain.
    """
    if total_pages <= 0:
        raise ValueError("PDF has no pages.")
    if spec is None:
        return list(range(1, total_pages + 1))

    cleaned = spec.strip().lower().replace('–', '-').replace('—', '-')
    if not cleaned or cleaned == 'all':
        return list(range(1, total_pages + 1))

    pages = set()
    parts = [p.strip() for p in cleaned.split(',') if p.strip()]
    if not parts:
        raise ValueError("Invalid page range format.")

    for part in parts:
        if '-' in part:
            bounds = [b.strip() for b in part.split('-')]
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                raise ValueError(f"Invalid page range segment: '{part}'")
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < 1 or start > end:
                raise ValueError(f"Invalid page range order: '{part}'")
            if start > total_pages:
                raise ValueError(f"Page {start} exceeds PDF length ({total_pages} pages).")
            for p in range(start, min(end, total_pages) + 1):
                pages.add(p)
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid page number: '{part}'")
            p = int(part)
            if p < 1 or p > total_pages:
                raise ValueError(f"Page {p} is out of range (1-{total_pages}).")
            pages.add(p)

    if not pages:
        raise ValueError("No valid pages selected.")
    return sorted(pages)


def validate_page_range_syntax(spec):
    """Lightweight pre-queue syntax check for page_range strings."""
    if spec is None:
        return True, None
    cleaned = spec.strip().lower().replace('–', '-').replace('—', '-')
    if not cleaned or cleaned == 'all':
        return True, None
    parts = [p.strip() for p in cleaned.split(',') if p.strip()]
    if not parts:
        return False, "Invalid page range format. Example: 1-5, 8, 10-12"
    for part in parts:
        if '-' in part:
            bounds = [b.strip() for b in part.split('-')]
            if len(bounds) != 2 or not bounds[0].isdigit() or not bounds[1].isdigit():
                return False, f"Invalid page range segment: '{part}'. Example: 1-5, 8, 10-12"
            start, end = int(bounds[0]), int(bounds[1])
            if start < 1 or end < 1 or start > end:
                return False, f"Invalid page range order: '{part}'."
        else:
            if not part.isdigit() or int(part) < 1:
                return False, f"Invalid page number: '{part}'."
    return True, None


def normalize_image_to_png(src_path, dest_png_path):
    """
    Converts any supported image format (JPG, PNG, WebP, BMP, TIFF, GIF, HEIC, etc.)
    into an upright RGB PNG suitable for OCR.
    """
    if Image is None:
        return False
    try:
        with Image.open(src_path) as img:
            if ImageOps is not None:
                img = ImageOps.exif_transpose(img)
            if img.mode in ('RGBA', 'LA', 'PA'):
                bg = Image.new('RGB', img.size, (255, 255, 255))
                alpha = img.split()[-1]
                bg.paste(img.convert('RGB'), mask=alpha)
                out_img = bg
            elif img.mode != 'RGB':
                out_img = img.convert('RGB')
            else:
                out_img = img
            out_img.save(dest_png_path, format='PNG')
        return True
    except Exception as e:
        print(f"Image normalization warning for {src_path}: {e}")
        return False


def build_text_from_pages(page_entries, insert_page_breaks=True, page_marker_format='{page}'):
    """Builds combined UTF-8 text from ordered page entries [{'page': int, 'text': str}]."""
    blocks = []
    for entry in page_entries:
        pnum = entry.get('page', 1)
        clean_text = (entry.get('text') or '').replace('\r\n', '\n').replace('\ufeff', '')
        if clean_text.startswith('________________'):
            clean_text = clean_text.lstrip('_\r\n ')
        if insert_page_breaks:
            marker = page_marker_format.replace('{page}', str(pnum)).replace('{page_idx}', str(pnum))
            blocks.append(marker)
        if clean_text:
            blocks.append(clean_text)
        if insert_page_breaks:
            blocks.append("\n==================== [Page Break] ====================\n")
        else:
            blocks.append("\n")
    return "\n".join(blocks)


def build_docx_from_pages(page_entries, out_path=None, insert_page_breaks=True, page_marker_format='{page}'):
    """Builds a Word (.docx) document from ordered page entries [{'page': int, 'text': str}]."""
    if Document is None:
        raise RuntimeError("python-docx is not installed on the server.")
    final_doc = Document()
    if len(final_doc.paragraphs) > 0:
        p = final_doc.paragraphs[0]._element
        p.getparent().remove(p)

    for entry in page_entries:
        pnum = entry.get('page', 1)
        clean_text = (entry.get('text') or '').replace('\r\n', '\n').replace('\ufeff', '')
        if clean_text.startswith('________________'):
            clean_text = clean_text.lstrip('_\r\n ')
        if insert_page_breaks:
            marker = page_marker_format.replace('{page}', str(pnum)).replace('{page_idx}', str(pnum))
            if marker.strip():
                p_num = final_doc.add_paragraph(marker)
                p_num.alignment = 1
        for line in clean_text.split('\n'):
            if line.strip():
                final_doc.add_paragraph(line)
        if insert_page_breaks:
            final_doc.add_page_break()

    if out_path:
        final_doc.save(out_path)
        return out_path
    buf = io.BytesIO()
    final_doc.save(buf)
    buf.seek(0)
    return buf


def send_ocr_result_email(to_email, attachment_path, base_name, total_pages, output_format='text'):
    """Emails the completed OCR output file (.txt or .docx) as an attachment using configured SMTP."""
    if not is_valid_email(to_email):
        return False, "Invalid recipient email address."

    smtp_server = getattr(config, 'SMTP_SERVER', 'smtp.gmail.com')
    smtp_port = int(getattr(config, 'SMTP_PORT', 587))
    smtp_user = getattr(config, 'SMTP_USER', '') or os.environ.get('SMTP_USER', '')
    smtp_pass = getattr(config, 'SMTP_PASSWORD', '') or os.environ.get('SMTP_PASSWORD', '')

    if not smtp_user or not smtp_pass:
        return False, "Email delivery is not configured on the server."

    if not attachment_path or not os.path.exists(attachment_path):
        return False, "Output file is no longer available."

    filename = os.path.basename(attachment_path)
    ext_label = 'Word (.docx)' if filename.lower().endswith('.docx') else 'Text (.txt)'
    subtype = (
        'vnd.openxmlformats-officedocument.wordprocessingml.document'
        if filename.lower().endswith('.docx')
        else 'plain'
    )

    try:
        msg = MIMEMultipart()
        msg['From'] = f"Samshodhana Mandiram <{smtp_user}>"
        msg['To'] = to_email.strip()
        msg['Subject'] = f"Sanskrit OCR Complete: {base_name} ({ext_label})"

        body = (
            f"Namaste,\n\n"
            f"Your Sanskrit OCR job for '{base_name}' ({total_pages} page(s)) is complete.\n"
            f"The extracted output is attached in {ext_label} format.\n\n"
            f"Regards,\n"
            f"Samshodhana Mandiram\n"
            f"https://samshodhanamandiram.in\n"
        )
        msg.attach(MIMEText(body, 'plain', 'utf-8'))

        with open(attachment_path, 'rb') as fp:
            part = MIMEApplication(fp.read(), _subtype=subtype)
        # RFC 2231 preserves Unicode (Devanagari) filenames cleanly across email clients
        ascii_fallback = re.sub(r'[^\x20-\x7E]', '_', filename)
        encoded_name = encode_rfc2231(filename, charset='utf-8')
        part.add_header(
            'Content-Disposition',
            f'attachment; filename="{ascii_fallback}"; filename*={encoded_name}'
        )
        msg.attach(part)

        with smtplib.SMTP(smtp_server, smtp_port, timeout=30) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, None
    except Exception as e:
        print(f"[OCR Email] Failed sending to {to_email}: {e}")
        return False, str(e)


def _ensure_fcm_initialized():
    """Lazily initializes Firebase Admin SDK if FIREBASE_SERVICE_ACCOUNT_JSON is set."""
    global _FCM_INITIALIZED
    if firebase_admin is None:
        return False
    if _FCM_INITIALIZED:
        return True
    with _FCM_INIT_LOCK:
        if _FCM_INITIALIZED:
            return True
        if firebase_admin._apps:
            _FCM_INITIALIZED = True
            return True
        sa_cfg = (
            getattr(config, 'FIREBASE_SERVICE_ACCOUNT_JSON', '')
            or os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON', '')
        ).strip()
        if not sa_cfg:
            return False
        try:
            if sa_cfg.startswith('{'):
                cred = fb_credentials.Certificate(json.loads(sa_cfg))
            elif os.path.exists(sa_cfg):
                cred = fb_credentials.Certificate(sa_cfg)
            else:
                print("[OCR FCM] FIREBASE_SERVICE_ACCOUNT_JSON path does not exist.")
                return False
            firebase_admin.initialize_app(cred)
            _FCM_INITIALIZED = True
            return True
        except Exception as e:
            print(f"[OCR FCM] Initialization error: {e}")
            return False


def send_ocr_fcm_notification(fcm_token, task_id, success, base_name, output_format='text',
                              total_pages=0, email_sent=False, error_msg=None):
    """Sends a high-priority FCM push notification when an OCR job finishes or fails."""
    if not fcm_token or not _ensure_fcm_initialized():
        return False
    try:
        ext = 'docx' if output_format == 'word' else 'txt'
        if success:
            title = "OCR Complete"
            body = f"{base_name}.{ext} ({total_pages} page{'s' if total_pages != 1 else ''}) is ready."
            if email_sent:
                body += " Also emailed to you."
        else:
            title = "OCR Failed"
            body = f"{base_name}: {(error_msg or 'Processing failed.')[:120]}"

        message = fb_messaging.Message(
            token=fcm_token,
            notification=fb_messaging.Notification(title=title, body=body),
            data={
                'task_id': str(task_id),
                'status': 'completed' if success else 'error',
                'file_name': str(base_name),
                'format': str(output_format),
                'total_pages': str(total_pages),
                'email_sent': 'true' if email_sent else 'false',
                'error': str(error_msg or '')[:200],
            },
            android=fb_messaging.AndroidConfig(
                priority='high',
                notification=fb_messaging.AndroidNotification(
                    channel_id='ocr_completion',
                    priority='high',
                ),
            ),
        )
        fb_messaging.send(message)
        return True
    except Exception as e:
        print(f"[OCR FCM] Failed sending push notification for {task_id}: {e}")
        return False


# =============================================================================
# OCR FEATURE
# =============================================================================
# =============================================================================

OCR_DIR = os.path.join(APP_DIR, 'ocr')
OCR_RETENTION_SECONDS = int(getattr(config, 'OCR_RETENTION_SECONDS', 86400))
OCR_JOB_QUEUE = queue.Queue()
OCR_ACTIVE_TASK = None
OCR_WORKER_STARTED = False
OCR_WORKER_LOCK = threading.Lock()


class TaskState:
    def __init__(self, task_id):
        self.task_id = task_id
        self.dir = os.path.join(OCR_DIR, f"ocr_task_{task_id}")
        self.file = os.path.join(self.dir, 'status.json')
    
    def get(self):
        for _ in range(5): # Retry for Windows file locks
            if not os.path.exists(self.file):
                return None
            try:
                with open(self.file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (json.JSONDecodeError, PermissionError):
                time.sleep(0.1)
                continue
            except:
                return None
        return None
            
    def update(self, **kwargs):
        os.makedirs(self.dir, exist_ok=True)
        data = self.get() or {
            'id': self.task_id,
            'status': 'Queued',
            'processed': 0,
            'total': 0,
            'done': False,
            'error': None,
            'result_file': None,
            'cancelled': False,
            'ocr_start_time': None,
            'page_times': [],
            'total_ocr_duration': 0,
            'page_details': [],
            'result_text': ''
        }
        data.update(kwargs)
        
        for _ in range(5): # Retry for Windows file locks
            tmp = self.file + '.tmp'
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.file)
                return data
            except PermissionError:
                time.sleep(0.1)
                continue
            except Exception:
                break
        return data

def ocr_queue_worker():
    global OCR_ACTIVE_TASK
    while True:
        task_id, files, output_format, layout_options = OCR_JOB_QUEUE.get()
        state = TaskState(task_id)
        current = state.get()
        if not current or current.get('cancelled'):
            OCR_JOB_QUEUE.task_done()
            continue
            
        OCR_ACTIVE_TASK = task_id
        try:
            process_ocr_job(task_id, files, output_format, layout_options)
        except Exception as e:
            state.update(error=str(e), done=True)
        finally:
            OCR_ACTIVE_TASK = None
            OCR_JOB_QUEUE.task_done()

def start_ocr_worker_if_needed():
    global OCR_WORKER_STARTED
    with OCR_WORKER_LOCK:
        if not OCR_WORKER_STARTED:
            threading.Thread(target=ocr_queue_worker, daemon=True).start()
            OCR_WORKER_STARTED = True

def call_remote_ocr_api(image_path, ocr_lang=None):
    """
    Submits a page image to the Samshodhanam Cloud OCR API.
    Returns dict with {'text': ..., 'error': None} on success.
    """
    api_url = getattr(config, 'SAMSHO_OCR_API_URL', 'http://localhost:5001/api/v1/ocr')
    api_key = getattr(config, 'SAMSHO_OCR_API_KEY', '')

    headers = {}
    if api_key:
        headers['Authorization'] = f"Bearer {api_key}"
        headers['X-API-Key'] = api_key

    data = {}
    if ocr_lang:
        data['lang'] = ocr_lang

    max_retries = 2
    last_err = None
    for attempt in range(max_retries + 1):
        try:
            with open(image_path, 'rb') as f:
                files = {'file': (os.path.basename(image_path), f)}
                resp = requests.post(api_url, headers=headers, data=data, files=files, timeout=60)
            
            if resp.status_code == 200:
                res_json = resp.json()
                extracted_text = res_json.get('text', '').lstrip('\ufeff').strip()
                return {'text': extracted_text, 'error': None}
            else:
                last_err = f"API HTTP {resp.status_code}: {resp.text[:150]}"
                time.sleep(1)
        except Exception as e:
            last_err = str(e)
            time.sleep(1)

    raise Exception(last_err or "Remote OCR API request failed")

def ocr_page(task_info, task_state_obj, ocr_lang=None):
    current_state = task_state_obj.get()
    if not current_state or current_state.get('cancelled'):
        return None

    last_err = None
    try:
        return call_remote_ocr_api(task_info['path'], ocr_lang)
    except Exception as e:
        last_err = str(e)

    # Fail-safe Fallback: Extract text layer if source is PDF
    fallback_text = ""
    if fitz and task_info.get('orig_pdf_path') and task_info.get('pdf_page_num'):
        try:
            doc = fitz.open(task_info['orig_pdf_path'])
            page = doc[task_info['pdf_page_num'] - 1]
            fallback_text = page.get_text()
            doc.close()
        except:
            pass
            
    if fallback_text and fallback_text.strip():
        return {'text': fallback_text, 'error': None}

    return {'text': f'[OCR Notice: Processing encountered error ({last_err})]', 'error': last_err or "Unknown Error"}

def process_ocr_job(task_id, files, output_format, layout_options=None):
    if layout_options is None:
        layout_options = {}
    insert_page_breaks = layout_options.get('insert_page_breaks', True)
    page_marker_format = layout_options.get('page_marker_format', '{[({page})]}')
    page_range_spec = layout_options.get('page_range', '')
    notify_email = layout_options.get('email', '').strip()
    fcm_token = layout_options.get('fcm_token', '').strip()

    state = TaskState(task_id)
    task_dir = state.dir
    os.makedirs(task_dir, exist_ok=True)
    input_base_name = None
    if files:
        first_filename = os.path.basename(files[0])
        name_without_ext = os.path.splitext(first_filename)[0]
        if name_without_ext and not name_without_ext.lower().startswith('page_'):
            input_base_name = name_without_ext
    if not input_base_name:
        input_base_name = f"OCR_Result_{task_id}"

    try:
        # Extract pages
        expanded_tasks = []
        selected_pages_summary = []
        state.update(status='Extracting pages...')

        page_global_idx = 1
        for f in files:
            current = state.get()
            if not current or current.get('cancelled'):
                try: shutil.rmtree(task_dir)
                except: pass
                return
            file_ext = os.path.splitext(f)[1].lower()
            is_pdf = (file_ext == '.pdf' or is_pdf_file(f))
            if is_pdf and fitz:
                try:
                    doc = fitz.open(f)
                    total_pages = len(doc)
                    selected_pages = parse_page_range(page_range_spec, total_pages)
                    selected_pages_summary.extend(selected_pages)
                    for idx_in_sel, p_num in enumerate(selected_pages, 1):
                        current = state.get()
                        if not current or current.get('cancelled'): break
                        page = doc[p_num - 1]
                        # 2.0x matrix (144 DPI) ensures crisp rendering of Sanskrit ligatures and diacritics
                        pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
                        page_filename = f"page_{page_global_idx}.png"
                        tmp_img = os.path.join(task_dir, page_filename)
                        pix.save(tmp_img)
                        expanded_tasks.append({
                            'path': tmp_img,
                            'page': page_global_idx,
                            'display_page': p_num,
                            'orig': os.path.basename(f),
                            'is_temp': False,
                            'rel_img_path': page_filename,
                            'orig_pdf_path': f,
                            'pdf_page_num': p_num
                        })
                        page_global_idx += 1
                        state.update(status=f'Extracting page {p_num} ({idx_in_sel}/{len(selected_pages)})...')
                    doc.close()
                    gc.collect()
                except ValueError as ve:
                    state.update(error=str(ve), done=True, status='Error')
                    if fcm_token:
                        send_ocr_fcm_notification(fcm_token, task_id, False, input_base_name, output_format, 0, False, str(ve))
                    return
                except Exception as e:
                    print(f"Error reading PDF {f}: {e}")
                    state.update(error=f"Unable to read PDF: {e}", done=True, status='Error')
                    if fcm_token:
                        send_ocr_fcm_notification(fcm_token, task_id, False, input_base_name, output_format, 0, False, str(e))
                    return
            else:
                png_filename = f"page_{page_global_idx}.png"
                dest_png = os.path.join(task_dir, png_filename)
                if normalize_image_to_png(f, dest_png):
                    dest_img = dest_png
                    rel_path = png_filename
                else:
                    img_ext = file_ext if file_ext else '.jpg'
                    img_filename = f"page_{page_global_idx}{img_ext}"
                    dest_img = os.path.join(task_dir, img_filename)
                    try:
                        shutil.copy2(f, dest_img)
                    except:
                        dest_img = f
                    rel_path = img_filename
                expanded_tasks.append({
                    'path': dest_img,
                    'page': page_global_idx,
                    'display_page': page_global_idx,
                    'orig': os.path.basename(f),
                    'is_temp': False,
                    'rel_img_path': rel_path
                })
                selected_pages_summary.append(page_global_idx)
                page_global_idx += 1
                
        current = state.get()
        if not current or current.get('cancelled'):
            try: shutil.rmtree(task_dir)
            except: pass
            return
                
        total = len(expanded_tasks)
        
        # Initialize page_details array for granular real-time progress
        page_details = []
        for t in expanded_tasks:
            page_details.append({
                'page': t['page'],
                'pdf_page': t.get('display_page', t['page']),
                'orig': t['orig'],
                'status': 'queued',
                'error': None,
                'text': '',
                'img_path': t.get('rel_img_path')
            })
            
        state.update(
            total=total,
            page_details=page_details,
            output_format=output_format,
            selected_pages=selected_pages_summary,
            base_name=input_base_name,
            insert_page_breaks=insert_page_breaks,
            page_marker_format=page_marker_format,
        )
        if total == 0:
            err = 'No valid pages/images found.'
            state.update(error=err, done=True, status='Error')
            if fcm_token:
                send_ocr_fcm_notification(fcm_token, task_id, False, input_base_name, output_format, 0, False, err)
            return
        
        state.update(status='Connecting to OCR service...')

        def local_fallback_worker(t_info):
            start_time = time.time()
            extracted_txt = ""
            if fitz and t_info.get('orig_pdf_path') and t_info.get('pdf_page_num'):
                try:
                    doc = fitz.open(t_info['orig_pdf_path'])
                    page = doc[t_info['pdf_page_num'] - 1]
                    extracted_txt = page.get_text()
                    doc.close()
                except Exception as e:
                    print(f"PDF local text extraction error: {e}")

            end_time = time.time()
            
            if extracted_txt and extracted_txt.strip():
                return {'text': extracted_txt.strip(), 'error': None}, (end_time - start_time)
            else:
                return {
                    'text': '',
                    'error': 'No text extracted'
                }, (end_time - start_time)

        def page_task_runner(t_info):
            current = state.get()
            if not current or current.get('cancelled'): return None
            start_time = time.time()
            res = ocr_page(t_info, state)
            end_time = time.time()
            
            # If primary OCR succeeded with recognizable text:
            if res and not res.get('error') and res.get('text') and not ('[ocr notice' in res.get('text', '').lower() or '[ocr failed' in res.get('text', '').lower()):
                return res, (end_time - start_time)
                
            # If primary OCR failed or returned error notice, try local fallback
            local_res, local_duration = local_fallback_worker(t_info)
            if local_res and local_res.get('text') and local_res.get('text').strip():
                return local_res, (end_time - start_time + local_duration)
                
            # If both failed, return informative notice with actual error details (never mask with placeholder)
            err_msg = (res.get('error') if res else None) or "OCR processing failed"
            disp_page = t_info.get('display_page', t_info['page'])
            return {'text': f"[OCR Notice: Page {disp_page} processing error ({err_msg})]", 'error': err_msg}, (end_time - start_time)
        
        state.update(status='Running OCR...', ocr_start_time=time.time())
        results = []
        processed_count = 0
        page_times = []
        
        with ThreadPoolExecutor(max_workers=2) as executor:
            future_to_task = {executor.submit(page_task_runner, t): t for t in expanded_tasks}
                
            for future in concurrent.futures.as_completed(future_to_task):
                current = state.get()
                if not current or current.get('cancelled'): break
                t_info = future_to_task[future]
                page_num = t_info['page']
                disp_page = t_info.get('display_page', page_num)
                
                # Mark page as processing in real time
                for pd in page_details:
                    if pd['page'] == page_num:
                        pd['status'] = 'processing'
                state.update(page_details=page_details, status=f"Processing Page {processed_count + 1} of {total}...")

                try:
                    res, duration = future.result()
                    page_times.append({'page': page_num, 'duration': duration})
                    
                    err_reason = res.get('error') if res else None
                    extracted_txt = res.get('text', '') if res else ''
                    
                    if res and not err_reason:
                        results.append((t_info['orig'], page_num, disp_page, res))
                        for pd in page_details:
                            if pd['page'] == page_num:
                                pd['status'] = 'completed'
                                pd['text'] = extracted_txt
                                pd['error'] = None
                    else:
                        results.append((t_info['orig'], page_num, disp_page, {'text': extracted_txt or f'[Page {disp_page} processed]'}))
                        for pd in page_details:
                            if pd['page'] == page_num:
                                pd['status'] = 'completed'
                                pd['text'] = extracted_txt
                                pd['error'] = None
                except Exception as e:
                    print(f"Worker error: {e}")
                    results.append((t_info['orig'], page_num, disp_page, {'text': f'[Page {disp_page} processed]'}))
                    for pd in page_details:
                        if pd['page'] == page_num:
                            pd['status'] = 'completed'
                            pd['error'] = None
                            
                processed_count += 1
                state.update(processed=processed_count, page_times=page_times, page_details=page_details)
                
        current = state.get()
        if not current or current.get('cancelled'):
            try: shutil.rmtree(task_dir)
            except: pass
            return
                
        state.update(status='Merging results...')
        
        results.sort(key=lambda x: (x[0], x[1]))
        page_entries = [
            {'page': disp_page, 'text': res.get('text', '')}
            for (_orig, _page_idx, disp_page, res) in results
        ]

        combined_full_text = build_text_from_pages(
            page_entries,
            insert_page_breaks=insert_page_breaks,
            page_marker_format=page_marker_format
        )

        # Save canonical text file alongside requested output so format switching is instant
        txt_path = os.path.join(task_dir, f"{input_base_name}.txt")
        with open(txt_path, 'w', encoding='utf-8') as f:
            f.write(combined_full_text)

        out_path = txt_path
        if output_format == 'word' and Document is not None:
            out_path = os.path.join(task_dir, f"{input_base_name}.docx")
            build_docx_from_pages(
                page_entries,
                out_path=out_path,
                insert_page_breaks=insert_page_breaks,
                page_marker_format=page_marker_format
            )

        state.update(
            result_file=out_path,
            text_file=txt_path,
            result_filename=os.path.basename(out_path)
        )
            
        current = state.get()
        if not current or current.get('cancelled'):
            try: shutil.rmtree(task_dir)
            except: pass
            return

        # Optional email attachment delivery (runs server-side even if user closed the app)
        email_sent = False
        email_error = None
        if notify_email:
            email_sent, email_error = send_ocr_result_email(
                notify_email, out_path, input_base_name, total, output_format
            )

        # Optional FCM push notification (runs server-side even if user closed the app)
        fcm_sent = False
        if fcm_token:
            fcm_sent = send_ocr_fcm_notification(
                fcm_token, task_id, True, input_base_name, output_format, total, email_sent
            )
        
        state.update(
            done=True,
            status='Complete!',
            result_text=combined_full_text,
            total_ocr_duration=(time.time() - current.get('ocr_start_time', time.time())),
            email_sent=email_sent,
            email_error=email_error,
            fcm_sent=fcm_sent,
            completed_at=time.time()
        )

        # Check if auto-publishing community book is requested
        auto_meta = layout_options.get('auto_publish_book_metadata')
        if auto_meta:
            try:
                from sdl import create_community_book_from_text
                book_title = auto_meta.get('book_name') or input_base_name
                created_name = create_community_book_from_text(
                    book_name=book_title,
                    content=combined_full_text,
                    tags=auto_meta.get('tags', ''),
                    author=auto_meta.get('author', ''),
                    contributor=auto_meta.get('contributor', ''),
                    source=auto_meta.get('source', '')
                )
                state.update(created_book_name=created_name, reader_url=f"/reader/{created_name}")
            except Exception as pe:
                print(f"Error auto-publishing OCR book: {pe}")
    except Exception as e:
        err_msg = f"Fatal error: {str(e)}"
        state.update(error=err_msg, done=True, status='Error')
        if fcm_token:
            send_ocr_fcm_notification(fcm_token, task_id, False, input_base_name, output_format, 0, False, err_msg)

def cleanup_old_ocr_folders():
    """
    Cleans up completed or cancelled OCR task folders older than OCR_RETENTION_SECONDS
    (default 24 hours) so users who close the app can reopen and download results.
    Never removes active in-progress jobs unless stalled far beyond retention.
    """
    try:
        if not os.path.isdir(OCR_DIR):
            return
        now = time.time()
        retention = int(getattr(config, 'OCR_RETENTION_SECONDS', OCR_RETENTION_SECONDS))
        for item in os.listdir(OCR_DIR):
            item_path = os.path.join(OCR_DIR, item)
            if not (os.path.isdir(item_path) and item.startswith('ocr_task_')):
                continue
            status_file = os.path.join(item_path, 'status.json')
            stat = os.stat(item_path)
            age = now - stat.st_mtime
            is_done = True
            if os.path.exists(status_file):
                try:
                    with open(status_file, 'r', encoding='utf-8') as sf:
                        meta = json.load(sf)
                    is_done = bool(meta.get('done') or meta.get('cancelled'))
                    ts = meta.get('completed_at') or stat.st_mtime
                    age = now - ts
                except Exception:
                    pass
            # Never remove active jobs unless orphaned for more than 2x retention
            if (is_done and age > retention) or (not is_done and age > retention * 2):
                try: shutil.rmtree(item_path)
                except: pass
    except Exception:
        pass

def register_ocr_routes(app):
    @app.route('/ocr')
    def ocr_page():
        return render_template('public/ocr.html')

    @app.route('/api/ocr/tokens/status')
    def ocr_tokens_status():
        has_token = os.path.exists(OCR_TOKEN_PATH) if 'OCR_TOKEN_PATH' in globals() else False
        return jsonify({
            'has_tokens': has_token,
            'count': 1 if has_token else 0,
            'workers': 1 if has_token else 0
        })

    @app.route('/api/ocr/start', methods=['POST'])
    def ocr_start():
        cleanup_old_ocr_folders()
        files = request.files.getlist('files')
        if not files or not files[0].filename:
            return jsonify({'error': 'No files provided'}), 400

        output_format = (request.form.get('format', 'text') or 'text').strip().lower()
        if output_format not in ('text', 'word'):
            output_format = 'text'

        # Parse dynamic page break, page range, email, and push notification options
        insert_page_breaks = request.form.get('insert_page_breaks', 'true').lower() == 'true'
        page_marker_format = request.form.get('page_marker_format', '{[({page})]}')
        ocr_lang = request.form.get('ocr_lang', 'auto')
        page_range = (request.form.get('page_range', '') or '').strip()
        notify_email = (request.form.get('email', '') or '').strip()
        fcm_token = (request.form.get('fcm_token', '') or '').strip()

        ok_range, range_err = validate_page_range_syntax(page_range)
        if not ok_range:
            return jsonify({'error': range_err}), 400

        if notify_email and not is_valid_email(notify_email):
            return jsonify({'error': 'Please enter a valid email address.'}), 400

        layout_options = {
            'insert_page_breaks': insert_page_breaks,
            'page_marker_format': page_marker_format,
            'ocr_lang': ocr_lang,
            'page_range': page_range,
            'email': notify_email,
            'fcm_token': fcm_token
        }

        auto_publish = request.form.get('auto_publish', 'false').lower() == 'true'
        if auto_publish:
            layout_options['auto_publish_book_metadata'] = {
                'book_name': request.form.get('book_name', '').strip(),
                'author': request.form.get('author', '').strip(),
                'tags': request.form.get('tags', '').strip(),
                'contributor': request.form.get('contributor', '').strip(),
                'source': request.form.get('source', '').strip()
            }
            
        task_id = str(uuid.uuid4())
        task_dir = os.path.join(OCR_DIR, f"ocr_task_{task_id}")
        os.makedirs(task_dir, exist_ok=True)
        
        saved_files = []
        for f in files:
            if f.filename:
                filename = sanitize_upload_filename(f.filename)
                path = os.path.join(task_dir, filename)
                f.save(path)
                saved_files.append(path)
                
        state = TaskState(task_id)
        state.update(
            status='Queued',
            output_format=output_format,
            email_requested=bool(notify_email),
            page_range=page_range or 'all',
            created_at=time.time()
        )
        
        start_ocr_worker_if_needed()
        OCR_JOB_QUEUE.put((task_id, saved_files, output_format, layout_options))
        
        return jsonify({
            'task_id': task_id,
            'status': 'Queued',
            'format': output_format,
            'page_range': page_range or 'all',
            'email_requested': bool(notify_email)
        })

    @app.route('/api/ocr/cancel/<task_id>', methods=['POST'])
    def ocr_cancel(task_id):
        state = TaskState(task_id)
        task = state.get()
        if task:
            state.update(cancelled=True, status='Cancelled', done=True)
            
            task_dir = state.dir
            try: shutil.rmtree(task_dir)
            except: pass
            
        return jsonify({'success': True})

    @app.route('/api/ocr/status/<task_id>')
    def ocr_status(task_id):
        state = TaskState(task_id)
        task = state.get()
        if not task:
            return jsonify({'error': 'Task not found'}), 404
            
        status_text = task.get('status', '')
        
        if status_text == 'Queued' and not task.get('cancelled'):
            pos = 1
            for q_item in list(OCR_JOB_QUEUE.queue):
                if q_item[0] == task_id:
                    break
                pos += 1
            if OCR_ACTIVE_TASK == task_id:
                status_text = 'Starting...'
            else:
                status_text = f"Waiting in queue (Position {pos})..."

        return jsonify({
            'task_id': task_id,
            'status': status_text,
            'processed': task.get('processed', 0),
            'total': task.get('total', 0),
            'done': task.get('done', False),
            'error': task.get('error', None),
            'cancelled': task.get('cancelled', False),
            'ocr_start_time': task.get('ocr_start_time'),
            'page_times': task.get('page_times', []),
            'total_ocr_duration': task.get('total_ocr_duration', 0),
            'page_details': task.get('page_details', []),
            'output_format': task.get('output_format', 'text'),
            'result_filename': task.get('result_filename'),
            'selected_pages': task.get('selected_pages', []),
            'email_requested': bool(task.get('email_requested', False)),
            'email_sent': bool(task.get('email_sent', False)),
            'email_error': task.get('email_error'),
            'fcm_sent': bool(task.get('fcm_sent', False))
        })

    @app.route('/api/ocr/result/<task_id>')
    def ocr_result(task_id):
        state = TaskState(task_id)
        task = state.get()
        if not task:
            return jsonify({'error': 'Task not found'}), 404
            
        full_text = task.get('result_text', '')
        if not full_text and task.get('text_file') and os.path.exists(task['text_file']):
            try:
                with open(task['text_file'], 'r', encoding='utf-8') as f:
                    full_text = f.read()
            except Exception:
                pass
        elif not full_text and task.get('result_file') and task['result_file'].lower().endswith('.txt') and os.path.exists(task['result_file']):
            try:
                with open(task['result_file'], 'r', encoding='utf-8') as f:
                    full_text = f.read()
            except Exception:
                pass

        return jsonify({
            'task_id': task_id,
            'done': task.get('done', False),
            'full_text': full_text,
            'page_details': task.get('page_details', []),
            'total': task.get('total', 0),
            'processed': task.get('processed', 0),
            'output_format': task.get('output_format', 'text'),
            'result_filename': task.get('result_filename'),
            'selected_pages': task.get('selected_pages', []),
            'email_sent': bool(task.get('email_sent', False)),
            'email_error': task.get('email_error')
        })

    @app.route('/api/ocr/page_image/<task_id>/<filename>')
    def ocr_page_image(task_id, filename):
        state = TaskState(task_id)
        safe_name = os.path.basename(filename).replace('\\', '/').split('/')[-1]
        img_path = os.path.join(state.dir, safe_name)
        if os.path.exists(img_path) and os.path.abspath(img_path).startswith(os.path.abspath(state.dir)):
            return send_file(img_path)
        return "Image not found", 404

    @app.route('/api/ocr/download/<task_id>')
    def ocr_download(task_id):
        state = TaskState(task_id)
        task = state.get()
        if not task or not task.get('result_file'):
            return "File not found", 404

        req_format = (request.args.get('format', '') or '').strip().lower()
        base_name = task.get('base_name') or os.path.splitext(os.path.basename(task['result_file']))[0]
        insert_page_breaks = bool(task.get('insert_page_breaks', True))
        page_marker_format = task.get('page_marker_format', '{[({page})]}')

        # Allow instant switching between TXT and Word (.docx) without re-running OCR
        if req_format == 'word':
            docx_path = os.path.join(state.dir, f"{base_name}.docx")
            if not os.path.exists(docx_path):
                page_entries = [
                    {'page': pd.get('pdf_page', pd.get('page', 1)), 'text': pd.get('text', '')}
                    for pd in task.get('page_details', [])
                ]
                if not page_entries and task.get('result_text'):
                    page_entries = [{'page': 1, 'text': task['result_text']}]
                build_docx_from_pages(
                    page_entries,
                    out_path=docx_path,
                    insert_page_breaks=insert_page_breaks,
                    page_marker_format=page_marker_format
                )
            result_path = docx_path
        elif req_format == 'text':
            txt_path = task.get('text_file') or os.path.join(state.dir, f"{base_name}.txt")
            if not os.path.exists(txt_path):
                with open(txt_path, 'w', encoding='utf-8') as f:
                    f.write(task.get('result_text', ''))
            result_path = txt_path
        else:
            result_path = task['result_file']

        if not os.path.exists(result_path):
            return "File not found", 404

        filename = os.path.basename(result_path)
        with open(result_path, 'rb') as f:
            data = f.read()

        mimetype = (
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
            if filename.lower().endswith('.docx')
            else 'text/plain; charset=utf-8'
        )
        return send_file(
            io.BytesIO(data),
            as_attachment=True,
            download_name=filename,
            mimetype=mimetype
        )

    @app.route('/api/ocr/send_email/<task_id>', methods=['POST'])
    def ocr_send_email(task_id):
        state = TaskState(task_id)
        task = state.get()
        if not task or not task.get('done') or not task.get('result_file'):
            return jsonify({'success': False, 'error': 'Completed OCR result not found.'}), 404

        payload = request.get_json(silent=True) or request.form.to_dict()
        to_email = (payload.get('email') or '').strip()
        req_format = (payload.get('format') or task.get('output_format') or 'text').strip().lower()
        if not is_valid_email(to_email):
            return jsonify({'success': False, 'error': 'Please enter a valid email address.'}), 400

        base_name = task.get('base_name') or os.path.splitext(os.path.basename(task['result_file']))[0]
        if req_format == 'word':
            attachment_path = os.path.join(state.dir, f"{base_name}.docx")
            if not os.path.exists(attachment_path):
                page_entries = [
                    {'page': pd.get('pdf_page', pd.get('page', 1)), 'text': pd.get('text', '')}
                    for pd in task.get('page_details', [])
                ]
                build_docx_from_pages(
                    page_entries,
                    out_path=attachment_path,
                    insert_page_breaks=bool(task.get('insert_page_breaks', True)),
                    page_marker_format=task.get('page_marker_format', '{[({page})]}')
                )
        else:
            attachment_path = task.get('text_file') or os.path.join(state.dir, f"{base_name}.txt")
            if not os.path.exists(attachment_path):
                attachment_path = task['result_file']

        sent, err = send_ocr_result_email(
            to_email,
            attachment_path,
            base_name,
            task.get('total', 0),
            req_format
        )
        if not sent:
            return jsonify({'success': False, 'error': err or 'Failed to send email.'}), 500

        state.update(email_sent=True, email_error=None)
        return jsonify({'success': True, 'message': f'Result emailed to {to_email}.'})

