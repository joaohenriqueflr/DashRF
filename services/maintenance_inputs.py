"""Extract reference examples without imposing operational import column names."""

import base64
from email import policy
from email.parser import BytesParser
import hashlib
from html.parser import HTMLParser
import io
from pathlib import Path
import zipfile


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT = 30000
SUPPORTED = {'.txt', '.csv', '.tsv', '.json', '.md', '.html', '.htm', '.eml', '.xlsx'}


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1
        if tag in ('br', 'p', 'div', 'tr', 'li'):
            self.parts.append('\n')
        elif tag in ('td', 'th'):
            self.parts.append('\t')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_html(text):
    parser = PlainHTML()
    parser.feed(text)
    return ''.join(parser.parts)


def extract_example(raw, filename):
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise ValueError('Use TXT, CSV, TSV, JSON, MD, HTML, EML ou XLSX. Exporte emails MSG como EML.')
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ValueError('Cada exemplo deve ter conteúdo e no máximo 10 MB.')
    if suffix == '.xlsx':
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise ValueError('Instale requirements-ai.txt no ambiente do painel para ler XLSX.') from exc
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                if sum(item.file_size for item in archive.infolist()) > 50 * 1024 * 1024:
                    raise ValueError('O XLSX descompactado excede 50 MB.')
            workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
            parts, size = [], 0
            try:
                for sheet in workbook.worksheets[:10]:
                    parts.append(f'\nPlanilha: {sheet.title}\n')
                    for row in sheet.iter_rows(max_row=201, max_col=60, values_only=True):
                        line = '\t'.join('' if value is None else str(value)[:2000] for value in row)
                        parts.append(line)
                        size += len(line) + 1
                        if size >= MAX_TEXT:
                            break
                    if size >= MAX_TEXT:
                        break
            finally:
                workbook.close()
            text = '\n'.join(parts)
            notice = 'Amostra: até 10 planilhas, 201 linhas e 60 colunas por planilha; fórmulas usam o último valor salvo.'
        except (zipfile.BadZipFile, KeyError, OSError) as exc:
            raise ValueError('Não foi possível ler este XLSX. Envie um arquivo válido.') from exc
    elif suffix == '.eml':
        message = BytesParser(policy=policy.default).parsebytes(raw)
        body = message.get_body(preferencelist=('plain', 'html'))
        if body is None:
            raise ValueError('O email não tem corpo legível. Envie seus anexos separadamente.')
        try:
            content = body.get_content()
            content = plain_html(content) if body.get_content_type() == 'text/html' else content
        except (LookupError, UnicodeError) as exc:
            raise ValueError('Não foi possível ler a codificação do email.') from exc
        headers = '\n'.join(f'{name}: {message.get(name, "")}' for name in ('From', 'To', 'Subject', 'Date'))
        attachments = [part.get_filename() or '(sem nome)' for part in message.iter_attachments()]
        text = headers + '\n\n' + content
        notice = 'Corpo e cabeçalhos do email; envie anexos do email separadamente.'
        if attachments:
            text += '\nAnexos não extraídos: ' + ', '.join(attachments)
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('cp1252', errors='replace')
        if '\x00' in text:
            raise ValueError('O arquivo não parece ser texto legível.')
        text = plain_html(text) if suffix in ('.html', '.htm') else text
        notice = 'Conteúdo textual do arquivo.'
    if not text.strip():
        raise ValueError('O exemplo não contém texto legível.')
    if len(text) > MAX_TEXT:
        notice += f' Conteúdo limitado aos primeiros {MAX_TEXT:,} caracteres.'
    return text[:MAX_TEXT], notice


def decode_uploads(contents, filenames):
    if not contents:
        return []
    if not isinstance(contents, list) or not isinstance(filenames, list) or len(contents) != len(filenames) or len(contents) > 5:
        raise ValueError('Envie até cinco exemplos por mensagem.')
    result = []
    for encoded, name in zip(contents, filenames):
        if not isinstance(name, str) or not name or len(name) > 255:
            raise ValueError('Nome de arquivo inválido.')
        name = name.replace('\\', '/').rsplit('/', 1)[-1]
        if not isinstance(encoded, str) or len(encoded) > MAX_FILE_BYTES * 4 // 3 + 1024:
            raise ValueError('Cada exemplo deve ter no máximo 10 MB.')
        try:
            raw = base64.b64decode(encoded.split(',', 1)[1], validate=True)
        except (ValueError, IndexError) as exc:
            raise ValueError('Upload inválido. Selecione o arquivo novamente.') from exc
        text, notice = extract_example(raw, name)
        result.append(dict(name=name, raw=raw, text=text, notice=notice, digest=hashlib.sha256(raw).hexdigest()))
    return result
