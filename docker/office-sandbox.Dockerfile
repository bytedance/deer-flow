FROM python:3.11

RUN apt-get update && apt-get install -y --no-install-recommends \
    nodejs npm libreoffice-writer libreoffice-calc pandoc poppler-utils \
    fonts-noto-cjk fonts-liberation tesseract-ocr tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*
RUN npm install --prefix /opt/office --ignore-scripts --no-audit --no-fund docx@9
ENV NODE_PATH=/opt/office/node_modules
RUN python -m pip install --no-cache-dir python-docx defusedxml lxml \
    reportlab pypdf pdfplumber pdf2image pillow pytesseract \
    openpyxl pandas 'markitdown[xlsx]' \
    && python -m pip check && node -e "require('docx')" && soffice --version
