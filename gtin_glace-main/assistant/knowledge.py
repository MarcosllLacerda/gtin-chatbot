import json
import re
import unicodedata
from collections import Counter
from difflib import get_close_matches
from pathlib import Path


MODULES = json.loads(Path(__file__).with_name("knowledge.json").read_text(encoding="utf-8"))
PAGES = {name: module for name, module in MODULES.items() if "endpoint" in module}
MODULE_BY_ENDPOINT = {module["endpoint"]: name for name, module in PAGES.items()}
STOP_WORDS = set(
    "a ao as com da das de dela dele do dos e ela ele em essa esse esta este eu ex isso isto la me "
    "minha meu na nas no nos o os ou para pela pelo por pq que qual quais se sem ser sua seu tem ter um uma "
    "uns umas voce como quando onde porque pode posso fazer saber usando usar glace".split()
)
SYNONYMS = {
    "adiciono": "adicionar", "cadastro": "cadastrar", "cadastrei": "cadastrar",
    "crio": "criar", "registro": "registrar", "registrei": "registrar",
    "escaneio": "escanear", "leitor": "scanner", "balanco": "estoque",
    "estoke": "estoque", "recieta": "receita", "mercadoria": "produto",
    "encomenda": "pedido", "ganho": "lucro", "cmp": "cmpm", "nfe": "fiscal",
}
PAGE_REFERENCE = re.compile(
    r"\b(?:nesta (?:pagina|tela|secao)|nesse modulo|neste modulo|nessa (?:pagina|tela)|"
    r"ness[ea] (?:grafico|indicador)|esse (?:indicador|grafico)|essa (?:tela|pagina)|"
    r"faz(?:er|o) aqui|(?:esta|a) pagina atual)\b"
)
FOLLOW_UP = re.compile(
    r"^(?:e\b|entao\b|mas\b|por que\b)|\b(?:isso|aquilo|desse|dessa|mais detalhes|outro exemplo)\b"
)


def normalize(text):
    return "".join(
        char for char in unicodedata.normalize("NFKD", text.casefold())
        if not unicodedata.combining(char)
    )


def tokens(text):
    for word in re.findall(r"[a-z]{2,}", normalize(text)):
        if word in STOP_WORDS:
            continue
        if len(word) > 4 and word.endswith("s"):
            word = word[:-1]
        yield SYNONYMS.get(word, word)


ARTICLES = [
    (name, article, set(tokens(article["title"] + " " + article["terms"])),
     set(tokens(article["title"])), set(tokens(article["text"])))
    for name, module in MODULES.items()
    for article in module["articles"]
]
VOCABULARY = sorted(set().union(*(keywords for _, _, keywords, _, _ in ARTICLES)))
VOCABULARY_SET = set(VOCABULARY)
FREQUENCY = Counter(word for _, _, keywords, _, _ in ARTICLES for word in keywords)
GENERIC = set("abrir ajuda alterar atual cadastrar campo codigo criar dado editar exemplo fechar "
              "filtro historico incluir indicador menu mudar novo opcao pagina real registrar secao "
              "sistema status tabela tela tempo usuario valor".split())


def retrieve(message, history, module):
    query = set(tokens(message))
    for word in sorted(query - VOCABULARY_SET):
        if len(word) >= 5:
            query.update(get_close_matches(word, VOCABULARY, n=1, cutoff=0.83))

    if PAGE_REFERENCE.search(normalize(message)):
        query.update(tokens(PAGES[module]["title"]))

    prior = set()
    if history and FOLLOW_UP.search(normalize(message)):
        prior = set(tokens(history[-1]["question"] + " " + history[-1]["answer"]))

    ranks = []
    grounded = False
    for name, article, keywords, title, body in ARTICLES:
        matches = query & keywords
        if matches - GENERIC or len(matches) >= 2:
            grounded = True
        if prior and (prior & keywords) - GENERIC:
            grounded = True
        score = sum(
            (1.5 if word in GENERIC else 4) / FREQUENCY[word] ** 0.5
            for word in sorted(matches)
        )
        score += len(query & title) * 0.9
        score += min(2, len(query & body)) * 0.5
        score += min(4, len(prior & keywords)) * 0.65
        score += 0.5 if name == module else 0
        ranks.append((score, name, article))

    ranked = sorted(ranks, key=lambda entry: entry[0], reverse=True)
    minimum = 0.65 if prior else 1
    return [(name, article) for score, name, article in ranked[:3] if score >= minimum] if grounded else []
