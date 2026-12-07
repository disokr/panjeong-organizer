import sys
import time
import pypdfium2 as pdfium
from paddleocr import PaddleOCR

pdf = pdfium.PdfDocument(sys.argv[1])
page = pdf[0]
full = page.render(scale=3).to_pil()
page.close()
pdf.close()

w, h = full.size
top = full.crop((0, 0, w, int(h * 0.5)))   # 위쪽 절반만
full.save("t_full.png")
top.save("t_top.png")


def run(name, ocr, path):
    start = time.time()
    result = ocr.predict(path)
    sec = time.time() - start
    lines = []
    for r in result:
        lines += r["rec_texts"]
    print(f"[{name}] {sec:.1f}초, {len(lines)}줄")
    return lines


common = dict(
    use_doc_orientation_classify=False,
    use_doc_unwarping=False,
    use_textline_orientation=False,
)

print("=== A: 기존 모델(server 검출) ===")
a = PaddleOCR(lang="korean", **common)
run("A 전체 1회차", a, "t_full.png")
run("A 전체 2회차", a, "t_full.png")
run("A 위쪽절반", a, "t_top.png")

print("=== B: 가벼운 검출 모델(mobile) ===")
b = PaddleOCR(
    text_detection_model_name="PP-OCRv5_mobile_det",
    text_recognition_model_name="korean_PP-OCRv5_mobile_rec",
    **common,
)
run("B 전체 1회차", b, "t_full.png")
run("B 전체 2회차", b, "t_full.png")
lines = run("B 위쪽절반", b, "t_top.png")

print()
print("===== B 위쪽절반 인식 결과 =====")
for line in lines:
    print(line)
    