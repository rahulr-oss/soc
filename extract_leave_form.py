import json
import os
import re
import sys
from pathlib import Path
from typing import List, Optional
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# Set GEMINI_API_KEY in your environment / .env.local
API_KEY = os.environ.get("GEMINI_API_KEY", "")


class AdjustmentRow(BaseModel):
    raw_period: str = Field(
        description="Exact text written in the 'Period' cell (e.g., '4', '4,5', '4, 5')."
    )
    periods: List[int] = Field(
        description="Individual period numbers as integers. For '4,5', return [4, 5]."
    )
    staff_member_name: str = Field(
        description="Full text in the 'Name of the Staff Member' column for this row (including ID prefix if written)."
    )


class LeaveApplicationData(BaseModel):
    applicant_name: str = Field(
        description="Handwritten/printed name next to 'Name of the Staff Member :' at the top."
    )
    employee_id: str = Field(
        description="Handwritten/printed ID next to 'Employee ID.' at the top."
    )
    leave_date: Optional[str] = Field(
        default=None,
        description="Leave date written on the form in YYYY-MM-DD format if clearly legible; otherwise null."
    )
    confidence: str = Field(
        default="high",
        description="Overall OCR extraction confidence: 'high', 'medium', or 'low'."
    )
    uncertain_fields: List[str] = Field(
        default_factory=list,
        description="Names of any fields that were smudged, ambiguous, or unreadable. Empty list if all fields are clear."
    )
    class_work_adjustments: List[AdjustmentRow] = Field(
        default_factory=list,
        description="All populated rows from the 'Class Work Adjustment' table grid. Ignore completely blank rows."
    )


def expand_periods(raw_period: str, fallback_periods: List[int]) -> List[int]:
    if not raw_period:
        return fallback_periods

    expanded = []
    tokens = re.split(r"[,&/\s]+", raw_period.strip())
    for token in tokens:
        if not token:
            continue
        if "-" in token:
            parts = token.split("-")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                start, end = int(parts[0]), int(parts[1])
                expanded.extend(range(start, end + 1))
        elif token.isdigit():
            expanded.append(int(token))

    return list(dict.fromkeys(expanded)) if expanded else fallback_periods


def get_mime_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".pdf": "application/pdf",
    }
    if ext not in mime_map:
        raise ValueError(f"Unsupported file format '{ext}'. Allowed: .jpg, .jpeg, .png, .pdf")
    return mime_map[ext]


def parse_leave_form(file_path: str) -> dict:
    api_key = os.environ.get("GEMINI_API_KEY") or API_KEY
    if not api_key or api_key in {"key", "PASTE_YOUR_API_KEY_HERE"}:
        raise ValueError("Missing GEMINI_API_KEY in environment or extract_leave_form.py.")

    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path.resolve()}")

    mime_type = get_mime_type(path)
    file_bytes = path.read_bytes()

    client = genai.Client(api_key=api_key)

    prompt = """
    Extract the handwritten and printed details from this Aditya University Leave Application form.
    1. Top Applicant Section (Faculty 1):
       - Extract 'Name of the Staff Member :'
       - Extract 'Employee ID.'
       - Extract the leave date in YYYY-MM-DD format if clearly written on the form; otherwise return null.
    2. 'Class Work Adjustment' Table Grid:
       - Extract every row that has data filled in (skip empty rows).
       - Extract the 'Period' column. Note: If multiple periods are written in one cell like '4,5' or '4, 5', include both numbers in the 'periods' list (e.g., [4, 5]).
       - Extract the 'Name of the Staff Member' column (the substitute faculty member, including Employee ID prefix like '361 - RVS Lalitha').
    3. Confidence Reporting:
       - Do NOT guess illegible or smudged values. If any field is unclear, set confidence to 'low' and list the field name in uncertain_fields.
    """

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=LeaveApplicationData,
        ),
    )

    parsed = LeaveApplicationData.model_validate_json(response.text)

    structured_rows = []
    expanded_schedule = []

    for row in parsed.class_work_adjustments:
        clean_periods = expand_periods(row.raw_period, row.periods)
        structured_rows.append({
            "raw_period": row.raw_period,
            "periods": clean_periods,
            "Name of the Staff Member": row.staff_member_name.strip(),
        })
        for p in clean_periods:
            expanded_schedule.append({
                "Period": p,
                "Name of the Staff Member": row.staff_member_name.strip(),
            })

    result = {
        "Faculty 1 (Applicant)": {
            "Name of the Staff Member": parsed.applicant_name.strip(),
            "Employee ID": parsed.employee_id.strip(),
        },
        "Table Grid Rows": structured_rows,
        "Expanded Period Adjustments": expanded_schedule,
    }
    if parsed.leave_date and parsed.leave_date.strip():
        result["Leave Date"] = parsed.leave_date.strip()
    if parsed.confidence:
        result["confidence"] = parsed.confidence.strip().lower()
    if parsed.uncertain_fields:
        result["uncertain_fields"] = parsed.uncertain_fields
    return result


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        input_file = sys.argv[1]
    else:
        input_file = input("Enter the image or PDF filename: ").strip().strip('"')

    result = parse_leave_form(input_file)

    faculty_1 = result["Faculty 1 (Applicant)"]
    print("\n=== FACULTY 1 (APPLICANT) ===")
    print(f"Name of the Staff Member : {faculty_1['Name of the Staff Member']}")
    print(f"Employee ID.             : {faculty_1['Employee ID']}\n")

    print("=== CLASS WORK ADJUSTMENT TABLE (ALL ROWS & EXPANDED PERIODS) ===")
    if not result["Expanded Period Adjustments"]:
        print("No class adjustments found.")
    else:
        for item in result["Expanded Period Adjustments"]:
            print(f"Period: {item['Period']} | Name of the Staff Member: {item['Name of the Staff Member']}")

    print("\n=== RAW JSON OUTPUT ===")
    print(json.dumps(result, indent=2))