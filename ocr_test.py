import sys
import time
import pypdfium2 as pdfium
from paddleocr import PaddleOCR

if len(sys.argv) < 2:
    print("사용법: python ocr_test.py PDF파일경로")
    sys.exit(1)

# 1) PDF 1페이지를 그림으로 바꾼다
pdf = pdfium.PdfDocument(sys.argv[1])
page = pdf[0]
image = page.render(scale=3).to_pil()   # 3배 크기(대략 216dpi)
image.save("ocr_page1.png")
page.close()
pdf.close()
print("그림 크기:", image.size)

# 2) 한국어 OCR 준비 (처음 실행 땐 인식 모델을 내려받아 오래 걸림)
start = time.time()
ocr = PaddleOCR(
    lang="korean",
    use_doc_orientation_classify=False,
    use_doc_unwarping=False,
    use_textline_orientation=False,
)
print(f"OCR 준비: {time.time() - start:.1f}초")

# 3) 글자 읽기
start = time.time()
result = ocr.predict("ocr_page1.png")
print(f"OCR 실행: {time.time() - start:.1f}초")

for res in result:
    for line in res["rec_texts"]:
        print(line)