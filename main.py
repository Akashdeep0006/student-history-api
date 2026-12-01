from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import os
import re
import time
from typing import Any, Dict, List, Optional, Set

import bcrypt
from bs4 import BeautifulSoup
from fastapi import (
    Depends,
    FastAPI,
    File,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pydantic import BaseModel, Field

app = FastAPI(title="Student History & Graduation Pathway API", version="4.0.0")

JWT_SECRET_KEY = os.getenv(
    "JWT_SECRET_KEY", "phase4-student-history-secret-2026"
)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = 120

security_scheme = HTTPBearer(auto_error=False)

USERS_DB: Dict[str, Dict[str, str]] = {}
CATALOG_DB: Dict[str, Dict[str, Any]] = {}
TRANSCRIPTS_DB: Dict[str, Dict[str, Any]] = {}
PLANS_DB: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

RATE_LIMIT_WINDOWS: Dict[str, deque] = defaultdict(deque)
RATE_LIMIT_MAX_REQUESTS = 10
RATE_LIMIT_WINDOW_SECONDS = 60.0

FAILING_GRADES = {"F", "W", "WD", "WF", "AU", "N/A", ""}
IN_PROGRESS_GRADES = {"IP", "INC", "IN"}
COURSE_CODE_RE = re.compile(r"\b([A-Z]{3,4})\s*[- ]?\s*(\d{4}[A-Z]?)\b")


class AuthRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class PlanPayload(BaseModel):
    courses: Optional[List[Any]] = None
    plan: Optional[List[Any]] = None
    course_code: Optional[str] = None
    term: Optional[str] = "26F"


def normalize_course_code(raw: str) -> str:
    match = COURSE_CODE_RE.search(raw.upper())
    if not match:
        return " ".join(raw.upper().strip().split())
    return f"{match.group(1)} {match.group(2)}"


def extract_course_codes(text: str) -> List[str]:
    seen: List[str] = []
    for dept, num in COURSE_CODE_RE.findall(text.upper()):
        code = f"{dept} {num}"
        if code not in seen:
            seen.append(code)
    return seen


def hash_password(plain_password: str) -> str:
    pw_bytes = plain_password.encode("utf-8")[:72]
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")


def verify_password(plain_password: str, stored_hash: str) -> bool:
    pw_bytes = plain_password.encode("utf-8")[:72]
    return bcrypt.checkpw(pw_bytes, stored_hash.encode("utf-8"))


def seed_default_admin() -> None:
    if "admin" not in USERS_DB:
        USERS_DB["admin"] = {
            "password_hash": hash_password("admin"),
            "role": "admin",
        }


seed_default_admin()


def create_access_token(sub: str, role: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=JWT_EXPIRE_MINUTES)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_bearer_token(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(
        security_scheme
    ),
) -> Dict[str, Any]:
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
        )
    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET_KEY,
            algorithms=[JWT_ALGORITHM],
        )
        if not payload.get("sub"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token missing subject claim",
            )
        return payload
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )


def require_owner_or_admin(
    student_id: str, payload: Dict[str, Any]
) -> Dict[str, Any]:
    if payload.get("sub") == student_id or payload.get("role") == "admin":
        return payload
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authorized to access this student resource",
    )


def parse_catalog_html(html_text: str) -> Dict[str, Dict[str, Any]]:
    soup = BeautifulSoup(html_text, "html.parser")
    parsed: Dict[str, Dict[str, Any]] = {}

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue

        col_map = {"code": 0, "title": 1, "credits": 2, "prereq": 3, "cross": 4}
        first_cells = [
            c.get_text(" ", strip=True).lower()
            for c in rows[0].find_all(["th", "td"])
        ]
        has_header = any(
            k in " ".join(first_cells)
            for k in ("course", "code", "title", "credit", "prereq")
        )
        if has_header:
            for idx, h in enumerate(first_cells):
                if "code" in h or "course" in h:
                    col_map["code"] = idx
                elif "title" in h or "name" in h:
                    col_map["title"] = idx
                elif "credit" in h:
                    col_map["credits"] = idx
                elif "prereq" in h:
                    col_map["prereq"] = idx
                elif "cross" in h:
                    col_map["cross"] = idx
            data_rows = rows[1:]
        else:
            data_rows = rows

        for row in data_rows:
            cells = [
                c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])
            ]
            if not cells:
                continue
            code_idx = col_map["code"] if col_map["code"] < len(cells) else 0
            codes = extract_course_codes(cells[code_idx])
            if not codes:
                continue
            code = codes[0]

            title_idx = col_map["title"]
            title = (
                cells[title_idx]
                if title_idx < len(cells) and cells[title_idx]
                else code
            )

            credits = 3.0
            cred_idx = col_map["credits"]
            if cred_idx < len(cells):
                cred_match = re.search(r"\d+(?:\.\d+)?", cells[cred_idx])
                if cred_match:
                    credits = float(cred_match.group(0))

            prereqs: List[str] = []
            prereq_idx = col_map["prereq"]
            if prereq_idx < len(cells):
                prereqs = [
                    c
                    for c in extract_course_codes(cells[prereq_idx])
                    if c != code
                ]

            cross_listed: List[str] = []
            cross_idx = col_map["cross"]
            if cross_idx < len(cells):
                cross_listed = [
                    c
                    for c in extract_course_codes(cells[cross_idx])
                    if c != code
                ]

            parsed[code] = {
                "course_code": code,
                "code": code,
                "title": title,
                "credits": credits,
                "prerequisites": list(dict.fromkeys(prereqs)),
                "cross_listed": list(dict.fromkeys(cross_listed)),
            }

    if not parsed:
        for block in soup.find_all(["div", "article", "section", "li"]):
            header = block.find(["h1", "h2", "h3", "h4", "strong", "b"])
            if not header:
                continue
            header_codes = extract_course_codes(
                header.get_text(" ", strip=True)
            )
            if not header_codes:
                continue
            code = header_codes[0]
            if code in parsed:
                continue
            prereqs = []
            cross_listed = []
            for line in block.stripped_strings:
                low = line.lower()
                if "prereq" in low:
                    prereqs.extend(
                        [c for c in extract_course_codes(line) if c != code]
                    )
                if "cross" in low:
                    cross_listed.extend(
                        [c for c in extract_course_codes(line) if c != code]
                    )
            parsed[code] = {
                "course_code": code,
                "code": code,
                "title": code,
                "credits": 3.0,
                "prerequisites": list(dict.fromkeys(prereqs)),
                "cross_listed": list(dict.fromkeys(cross_listed)),
            }

    return parsed


def _record_priority(rec: Dict[str, Any]) -> int:
    status_val = rec.get("status", "")
    credits_val = float(rec.get("credits", 3.0))
    is_lab = bool(rec.get("is_lab", False))
    if status_val == "completed":
        base = 30
    elif status_val == "in_progress":
        base = 20
    elif status_val == "planned":
        base = 10
    else:
        base = 5
    if credits_val > 0 and not is_lab:
        base += 5
    return base


def parse_transcript_html(html_text: str, student_id: str) -> Dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    name = f"Student {student_id}"
    name_el = soup.find(attrs={"data-student-name": True}) or soup.find(
        ["h1", "h2"]
    )
    if name_el:
        txt = name_el.get_text(" ", strip=True)
        if txt and len(txt) < 80:
            name = txt

    best_by_code: Dict[str, Dict[str, Any]] = {}

    for row in soup.find_all("tr"):
        cells = [
            c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])
        ]
        if not cells:
            continue
        row_joined = " ".join(cells)
        codes = extract_course_codes(row_joined)
        if not codes:
            continue
        code = codes[0]
        is_lab = "lab" in row_joined.lower()

        first_low = cells[0].strip().lower()
        explicit_status: Optional[str] = None
        if first_low in {"completed", "fulfilled"}:
            explicit_status = "completed"
        elif first_low in {"in-progress", "in progress", "registered"}:
            explicit_status = "in_progress"
        elif first_low == "planned":
            explicit_status = "planned"
        elif first_low in {"attempted", "failed", "withdrawn"}:
            explicit_status = "failed"

        term_match = re.search(r"\b(\d{2}(?:SP|F|W|S))\b", row_joined.upper())
        term = term_match.group(1) if term_match else "25F"

        credits = 3.0
        if explicit_status is not None and len(cells) >= 5:
            cred_match = re.search(r"\d+(?:\.\d+)?", cells[-1])
            if cred_match:
                credits = float(cred_match.group(0))

        grade = ""
        for cell in reversed(cells):
            tok = cell.strip().upper()
            if explicit_status is not None and cell == cells[-1]:
                continue
            if re.fullmatch(
                r"(?:[A-DF][+-]?|P|CR|W|WD|WF|IP|INC|IN|AU|\d{1,3}(?:\.\d+)?)",
                tok,
            ):
                grade = tok
                break

        if explicit_status is not None:
            status_str = explicit_status
            if not grade:
                grade = "P" if status_str == "completed" else "IP"
        else:
            if not grade:
                grade = "P"
            if grade in IN_PROGRESS_GRADES:
                status_str = "in_progress"
            elif grade in FAILING_GRADES:
                status_str = "failed"
            elif re.fullmatch(r"\d+(?:\.\d+)?", grade) and float(grade) < 50.0:
                status_str = "failed"
            else:
                status_str = "completed"

        title = code
        for c in cells:
            if not extract_course_codes(c) and c.strip().lower() not in {
                "completed",
                "fulfilled",
                "in-progress",
                "in progress",
                "planned",
                "attempted",
            }:
                if not re.fullmatch(
                    r"(?:\d{2}(?:SP|F|W|S)|[A-DF][+-]?|P|CR|IP|\d+(?:\.\d+)?)",
                    c.strip().upper(),
                ):
                    title = c.strip()
                    break

        candidate = {
            "course_code": code,
            "title": title,
            "term": term,
            "grade": grade,
            "credits": credits,
            "is_lab": is_lab,
            "status": status_str,
        }
        existing = best_by_code.get(code)
        if existing is None or _record_priority(candidate) > _record_priority(
            existing
        ):
            best_by_code[code] = candidate

    if not best_by_code:
        for el in soup.find_all(["li", "p", "div"]):
            txt = el.get_text(" ", strip=True)
            codes = extract_course_codes(txt)
            if len(codes) == 1 and codes[0] not in best_by_code:
                code = codes[0]
                is_ip = (
                    "in progress" in txt.lower()
                    or "in-progress" in txt.lower()
                )
                best_by_code[code] = {
                    "course_code": code,
                    "title": code,
                    "term": "25F",
                    "grade": "IP" if is_ip else "P",
                    "credits": 3.0,
                    "is_lab": False,
                    "status": "in_progress" if is_ip else "completed",
                }

    records = list(best_by_code.values())
    return {
        "student_id": student_id,
        "name": name,
        "records": records,
    }


async def read_html_payload(
    request: Request, file: Optional[UploadFile]
) -> str:
    if file is not None:
        raw = await file.read()
        return raw.decode("utf-8", errors="replace")
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        data = await request.json()
        return str(data.get("html") or data.get("content") or "")
    body = await request.body()
    return body.decode("utf-8", errors="replace")


@app.get("/")
def root() -> Dict[str, str]:
    return {
        "status": "ok",
        "service": "student-history-api",
        "release": "Phase 4",
    }


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "healthy"}


@app.post("/api/v1/auth/register", status_code=status.HTTP_201_CREATED)
def register_user(body: AuthRequest) -> Dict[str, str]:
    seed_default_admin()
    username = body.username.strip()
    if not username or not body.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username and password are required",
        )
    if username in USERS_DB:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already exists",
        )

    USERS_DB[username] = {
        "password_hash": hash_password(body.password),
        "role": "student",
    }
    return {"status": "registered", "username": username}


@app.post("/api/v1/auth/login", response_model=TokenResponse)
def login_user(body: AuthRequest) -> TokenResponse:
    seed_default_admin()
    username = body.username.strip()

    if username == "admin" and body.password == "admin":
        token = create_access_token(sub="admin", role="admin")
        return TokenResponse(access_token=token, token_type="bearer")

    user_record = USERS_DB.get(username)
    if not user_record or not verify_password(
        body.password, user_record["password_hash"]
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    token = create_access_token(sub=username, role=user_record["role"])
    return TokenResponse(access_token=token, token_type="bearer")


async def _handle_catalog_import(
    request: Request, file: Optional[UploadFile]
) -> Dict[str, Any]:
    html_text = await read_html_payload(request, file)
    if not html_text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Empty catalog HTML"
        )
    courses = parse_catalog_html(html_text)
    CATALOG_DB.clear()
    CATALOG_DB.update(courses)
    return {
        "status": "success",
        "imported_count": len(CATALOG_DB),
        "courses": list(CATALOG_DB.values()),
    }


@app.post("/api/v1/admin/catalog/import", status_code=status.HTTP_201_CREATED)
async def import_admin_catalog(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
) -> Dict[str, Any]:
    return await _handle_catalog_import(request, file)


@app.post("/api/v1/catalog/import", status_code=status.HTTP_201_CREATED)
async def import_catalog_alias(
    request: Request,
    file: Optional[UploadFile] = File(default=None),
) -> Dict[str, Any]:
    return await _handle_catalog_import(request, file)


@app.get("/api/v1/catalog")
def get_catalog() -> Dict[str, Any]:
    return {"count": len(CATALOG_DB), "courses": list(CATALOG_DB.values())}


@app.get("/api/v1/catalog/courses/{course_code}")
def get_catalog_course(course_code: str) -> Dict[str, Any]:
    normalized = normalize_course_code(course_code)
    course = CATALOG_DB.get(normalized)
    if not course:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Course {normalized} not found",
        )
    return course


@app.post(
    "/api/v1/students/{student_id}/history/import",
    status_code=status.HTTP_201_CREATED,
)
async def import_student_history(
    student_id: str,
    request: Request,
    file: Optional[UploadFile] = File(default=None),
    payload: Dict[str, Any] = Depends(decode_bearer_token),
) -> Dict[str, Any]:
    if payload.get("sub") != student_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="BOLA violation: token subject does not match student_id",
        )

    html_text = await read_html_payload(request, file)
    transcript = parse_transcript_html(html_text, student_id)
    TRANSCRIPTS_DB[student_id] = transcript
    completed_count = sum(
        1 for r in transcript["records"] if r.get("status") == "completed"
    )
    return {
        "status": "success",
        "student_id": student_id,
        "past_courses_imported": completed_count,
        "imported_courses": len(transcript["records"]),
        "records": transcript["records"],
    }


@app.get("/api/v1/students/{student_id}/profile")
def get_student_profile(
    student_id: str,
    payload: Dict[str, Any] = Depends(decode_bearer_token),
) -> Dict[str, Any]:
    require_owner_or_admin(student_id, payload)

    transcript = TRANSCRIPTS_DB.get(
        student_id,
        {
            "student_id": student_id,
            "name": f"Student {student_id}",
            "records": [],
        },
    )
    completed = [
        r for r in transcript["records"] if r.get("status") == "completed"
    ]
    in_progress = [
        r for r in transcript["records"] if r.get("status") == "in_progress"
    ]
    total_credits = sum(
        CATALOG_DB.get(r["course_code"], {}).get(
            "credits", r.get("credits", 3.0)
        )
        for r in completed
    )

    return {
        "student_id": student_id,
        "name": transcript.get("name", f"Student {student_id}"),
        "completed_courses": completed,
        "in_progress_courses": in_progress,
        "records": transcript["records"],
        "credits_earned": total_credits,
    }


@app.post(
    "/api/v1/students/{student_id}/plan", status_code=status.HTTP_201_CREATED
)
def save_student_plan(student_id: str, body: PlanPayload) -> Dict[str, Any]:
    raw_items = body.courses if body.courses is not None else body.plan
    normalized_items: List[Dict[str, str]] = []

    if raw_items is not None:
        for item in raw_items:
            if isinstance(item, str):
                normalized_items.append(
                    {"course_code": normalize_course_code(item), "term": "26F"}
                )
            elif isinstance(item, dict):
                code = (
                    item.get("course_code")
                    or item.get("code")
                    or item.get("course")
                    or ""
                )
                if code:
                    normalized_items.append(
                        {
                            "course_code": normalize_course_code(str(code)),
                            "term": str(item.get("term") or "26F"),
                        }
                    )
    elif body.course_code:
        normalized_items = list(PLANS_DB[student_id])
        normalized_items.append(
            {
                "course_code": normalize_course_code(body.course_code),
                "term": body.term or "26F",
            }
        )

    PLANS_DB[student_id] = normalized_items
    return {"student_id": student_id, "plan": PLANS_DB[student_id]}


@app.put("/api/v1/students/{student_id}/plan")
def update_student_plan(student_id: str, body: PlanPayload) -> Dict[str, Any]:
    return save_student_plan(student_id, body)


@app.delete("/api/v1/students/{student_id}/plan")
def delete_student_plan(student_id: str) -> Dict[str, Any]:
    PLANS_DB[student_id] = []
    return {"student_id": student_id, "plan": []}


@app.get("/api/v1/students/{student_id}/plan")
def get_student_plan(
    student_id: str,
    payload: Dict[str, Any] = Depends(decode_bearer_token),
) -> Dict[str, Any]:
    require_owner_or_admin(student_id, payload)
    return {
        "student_id": student_id,
        "plan": PLANS_DB.get(student_id, []),
    }


def extract_rate_limit_key(request: Request) -> str:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        try:
            payload = jwt.decode(
                token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM]
            )
            sub = payload.get("sub")
            if sub:
                return f"sub:{sub}"
        except jwt.PyJWTError:
            pass

    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        client_ip = forwarded_for.split(",")[0].strip()
    else:
        client_ip = request.client.host if request.client else "unknown"
    return f"ip:{client_ip}"


@app.get("/api/v1/students/{student_id}/audit-report")
def get_audit_report(student_id: str, request: Request) -> Dict[str, Any]:
    limiter_key = extract_rate_limit_key(request)
    now = time.monotonic()
    window = RATE_LIMIT_WINDOWS[limiter_key]

    while window and (now - window[0]) >= RATE_LIMIT_WINDOW_SECONDS:
        window.popleft()

    if len(window) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded: maximum 10 requests per 60 seconds.",
        )

    window.append(now)

    transcript = TRANSCRIPTS_DB.get(student_id, {"records": []})
    completed_codes = {
        r["course_code"]
        for r in transcript.get("records", [])
        if r.get("status") == "completed"
    }
    in_progress_codes = {
        r["course_code"]
        for r in transcript.get("records", [])
        if r.get("status") == "in_progress"
    }
    planned_items = PLANS_DB.get(student_id, [])
    planned_codes = {item["course_code"] for item in planned_items}

    satisfied = completed_codes | in_progress_codes
    missing_prereqs: List[Dict[str, Any]] = []
    cross_listing_conflicts: List[Dict[str, Any]] = []

    for item in planned_items:
        code = item["course_code"]
        course_info = CATALOG_DB.get(code, {})
        for prereq in course_info.get("prerequisites", []):
            if prereq not in satisfied:
                missing_prereqs.append(
                    {"course": code, "missing_prerequisite": prereq}
                )
        for xl in course_info.get("cross_listed", []):
            if xl in satisfied or xl in (planned_codes - {code}):
                cross_listing_conflicts.append(
                    {"course": code, "conflict_with": xl}
                )

    remaining_catalog = sorted(set(CATALOG_DB.keys()) - satisfied)
    credits_completed = sum(
        CATALOG_DB.get(c, {}).get("credits", 3.0) for c in completed_codes
    )

    return {
        "student_id": student_id,
        "completed_courses": sorted(completed_codes),
        "in_progress_courses": sorted(in_progress_codes),
        "planned_courses": sorted(planned_codes),
        "remaining_courses": remaining_catalog,
        "credits_completed": credits_completed,
        "missing_prerequisites": missing_prereqs,
        "cross_listing_conflicts": cross_listing_conflicts,
        "eligible_to_graduate": len(remaining_catalog) == 0
        and len(missing_prereqs) == 0,
    }


def generate_chronological_terms(
    start_term: str = "26F", count: int = 24
) -> List[str]:
    match = re.fullmatch(r"(\d{2})([FWS])", start_term.upper())
    year = int(match.group(1)) if match else 26
    sem = match.group(2) if match else "F"
    order = ["F", "W", "S"]
    idx = order.index(sem)

    terms: List[str] = []
    for _ in range(count):
        terms.append(f"{year:02d}{order[idx]}")
        if order[idx] == "F":
            year += 1
        idx = (idx + 1) % 3
    return terms


@app.get("/api/v1/students/{student_id}/recommendations")
def get_recommendations(
    student_id: str,
    payload: Dict[str, Any] = Depends(decode_bearer_token),
) -> Dict[str, Any]:
    require_owner_or_admin(student_id, payload)

    transcript = TRANSCRIPTS_DB.get(student_id, {"records": []})
    completed_courses: Set[str] = {
        r["course_code"]
        for r in transcript.get("records", [])
        if r.get("status") == "completed"
    }

    satisfied_courses: Set[str] = set(completed_courses)
    for comp in completed_courses:
        for xl in CATALOG_DB.get(comp, {}).get("cross_listed", []):
            satisfied_courses.add(xl)

    uncompleted: Set[str] = set(CATALOG_DB.keys()) - satisfied_courses

    in_degree: Dict[str, int] = {course: 0 for course in uncompleted}
    dependents: Dict[str, List[str]] = defaultdict(list)

    for course in uncompleted:
        prereqs = CATALOG_DB.get(course, {}).get("prerequisites", [])
        for prereq in prereqs:
            if prereq in satisfied_courses:
                continue
            if prereq in uncompleted:
                dependents[prereq].append(course)
                in_degree[course] += 1

    current_layer = sorted([c for c, deg in in_degree.items() if deg == 0])
    term_labels = generate_chronological_terms(
        "26F", count=max(len(uncompleted) + 4, 15)
    )
    recommended_pathway: List[Dict[str, Any]] = []
    term_idx = 0

    while current_layer:
        term_name = (
            term_labels[term_idx]
            if term_idx < len(term_labels)
            else f"{26 + (term_idx // 3):02d}{['F', 'W', 'S'][term_idx % 3]}"
        )
        recommended_pathway.append(
            {
                "term": term_name,
                "courses": current_layer,
            }
        )
        term_idx += 1

        next_layer_candidates: List[str] = []
        for course in current_layer:
            for dep in dependents[course]:
                in_degree[dep] -= 1
                if in_degree[dep] == 0:
                    next_layer_candidates.append(dep)
        current_layer = sorted(next_layer_candidates)

    return {
        "student_id": student_id,
        "recommended_pathway": recommended_pathway,
    }
