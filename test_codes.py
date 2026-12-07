"""분류표 확인용. 터미널에서 test_codes.py를 실행하면 된다."""
from case_codes import CODES, classify_detail

samples = ["2024가합12345", "2024가단1", "2023드단1234", "2022느단55", "2021르123",
           "2024므5", "2024즈단3", "2020고단99", "2019고정742", "2023노100",
           "2023도1", "2024타경1234", "2023회단1", "2023하단10", "2024카합10",
           "2020누1", "2022헌마1", "2024푸1"]
print("[사건번호 예시 확인]")
for n in samples:
    d = classify_detail(n)
    print(f"  {n:<14} -> " + (f"{d['유형']} / {d['세분류']} / {d['심급']}" if d else "분류 못 함 (검토 필요로 감)"))

print(f"\n[분류표에 들어 있는 부호: {len(CODES)}개]")
groups = {}
for code, (kind, sub, level) in CODES.items():
    groups.setdefault(kind, []).append(f"{code}({sub}·{level})")
for kind, items in groups.items():
    print(f"\n{kind}")
    print("  " + ", ".join(items))
input("\n엔터를 누르면 종료됩니다.")
