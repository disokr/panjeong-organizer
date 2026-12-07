import sys
import pypdfium2 as pdfium


def extract_pages(pdf_path):
    """PDF 한 개를 열어서 페이지별 글자를 리스트로 돌려준다."""
    pdf = pdfium.PdfDocument(pdf_path)
    pages = []
    for i in range(len(pdf)):
        page = pdf[i]
        textpage = page.get_textpage()
        pages.append(textpage.get_text_range())
        textpage.close()
        page.close()
    pdf.close()
    return pages


if len(sys.argv) < 2:
    print("사용법: python read_pdf.py PDF파일경로")
    sys.exit(1)

path = sys.argv[1]
pages = extract_pages(path)

print(f"페이지 수: {len(pages)}")
for number, text in enumerate(pages, start=1):
    print(f"--- {number}페이지: 글자 수 {len(text)} ---")

print()
print("===== 1페이지 앞부분 (최대 1500자) =====")
print(pages[0][:1500])