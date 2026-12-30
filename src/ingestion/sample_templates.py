"""
Shared sample-data templates.

Each template is paired with a neutral summary clause. Summaries describe what the caller said,
never the category, so a summary can never hand the classifier the answer.
"""
import re

CATEGORIES = ["hot_lead", "nurture", "not_interested", "wrong_number"]

# (template text, neutral summary clause). Legacy English/Spanish templates are kept verbatim
# so summaries for the existing data can be rewritten from their transcripts.
TEMPLATES = {
    "en": {
        "hot_lead": [
            ("Yes I'm very interested, when can I see the property?", "said they are very interested and asked when they can see the property"),
            ("Can we schedule a tour this weekend?", "asked to schedule a tour this weekend"),
            ("What's the asking price, I want to move fast on this.", "asked about the price and said they want to move quickly"),
            ("I'm ready to make an offer, call me today.", "said they are ready to make an offer and asked for a call today"),
            ("Is it still available? I'd like to see it tomorrow.", "asked if the property is available and wants to see it tomorrow"),
            ("We're pre-approved and ready to move, when can we view it?", "said they are pre-approved and asked when they can view it"),
            ("Can you send me the address for the showing?", "asked for the showing address"),
            ("I want to put in an offer before someone else does.", "wants to submit an offer soon"),
        ],
        "nurture": [
            ("Still thinking about it, maybe in a few months.", "said they are still deciding and may revisit in a few months"),
            ("Can you send more listings like this one?", "asked for more similar listings"),
            ("Not ready yet but keep me posted.", "said they are not ready yet and asked to be kept updated"),
            ("I'm comparing a few options right now.", "said they are comparing several options"),
            ("Maybe next spring, we're not in a rush.", "said their timeline is next spring"),
            ("Just browsing for now, thanks.", "said they are only browsing"),
            ("Send me anything similar under 400k.", "asked for similar listings under 400k"),
            ("We need to sell our place first.", "said they need to sell their current home first"),
        ],
        "not_interested": [
            ("Please stop contacting me, not interested.", "asked not to be contacted again"),
            ("We already bought a house, thanks anyway.", "said they already bought a home"),
            ("Remove me from your list.", "asked to be removed from the contact list"),
            ("No longer looking, please don't follow up.", "said they are no longer looking and asked for no follow-up"),
            ("Not looking anymore, thanks.", "said they are no longer looking"),
            ("We decided to rent instead.", "said they decided to rent"),
            ("Please unsubscribe me.", "asked to be unsubscribed"),
        ],
        "wrong_number": [
            ("Who is this? You have the wrong number.", "did not recognize the sender and said the message was not meant for them"),
            ("I never inquired about any property.", "said they never made a property inquiry"),
            ("Sorry, this isn't the right number for that.", "said the message was not meant for them"),
            ("I think you texted the wrong person.", "said the message reached someone else"),
            ("I didn't sign up for anything.", "said they never signed up"),
            ("Who gave you this number?", "asked how the business got their contact details"),
        ],
    },
    "es": {
        "hot_lead": [
            ("Si, estoy muy interesado, cuando puedo ver la propiedad?", "said in Spanish they are very interested and asked when they can see the property"),
            ("Quiero hacer una oferta pronto.", "said in Spanish they want to make an offer soon"),
            ("Podemos ver la casa este fin de semana?", "asked in Spanish to see the home this weekend"),
            ("Cual es el precio? Quiero moverme rapido.", "asked in Spanish about the price and wants to move quickly"),
            ("Estoy listo para hacer una oferta, llameme hoy.", "said in Spanish they are ready to make an offer and asked for a call today"),
        ],
        "nurture": [
            ("Todavia lo estoy pensando, tal vez despues.", "said in Spanish they are still deciding"),
            ("Enviame mas opciones por favor.", "asked in Spanish for more options"),
            ("Todavia estoy comparando opciones.", "said in Spanish they are comparing options"),
            ("No estoy listo todavia, pero mantengame informado.", "said in Spanish they are not ready yet and asked to be kept updated"),
            ("Tal vez en unos meses.", "said in Spanish maybe in a few months"),
        ],
        "not_interested": [
            ("Por favor deje de contactarme, no me interesa.", "asked in Spanish not to be contacted again"),
            ("Ya compramos una casa, gracias.", "said in Spanish they already bought a home"),
            ("Borreme de su lista.", "asked in Spanish to be removed from the list"),
            ("Ya no estamos buscando.", "said in Spanish they are no longer looking"),
        ],
        "wrong_number": [
            ("Quien es? Tiene el numero equivocado.", "said in Spanish the message was not meant for them"),
            ("Nunca pregunte por ninguna propiedad.", "said in Spanish they never made a property inquiry"),
            ("Creo que se equivoco de persona.", "said in Spanish the message reached someone else"),
        ],
    },
}

# SMS-only replies that are never spoken on a call (used later for opt-out handling)
SMS_ONLY = {"en": {"not_interested": ["STOP", "Unsubscribe"]}, "es": {"not_interested": ["ALTO"]}}

OUTBOUND_TEMPLATES = [
    "Hi, this is Sarah from the brokerage following up on the listing you asked about.",
    "Just checking in, are you still interested in viewing the property?",
    "A new listing just came up that matches what you were looking for.",
    "Thanks for reaching out, when is a good time to talk?",
]

VOICEMAIL_TEMPLATES = [
    "Hi this is {name}, calling about the property listing, please call me back.",
    "Hey it's {name} again, just following up on my earlier message.",
    "This is {name}, I missed your call, try me back whenever.",
]

NOISY_TRANSCRIPT_FRAGMENTS = [
    "uh yeah so like I was uh calling about the [inaudible] property on uh",
    "[crosstalk] no I don't think that's uh right the price was [inaudible]",
    "hello uh hello can you [static] hear me I wanted to ask about",
]
NOISE_MARKERS = ["[inaudible]", "[static]", "[crosstalk]"]

LABEL_LEAK_TERMS = [
    "hot lead", "hot_lead", "nurture", "not interested", "not_interested",
    "wrong number", "wrong_number", "sentiment consistent",
]

ABBREVIATIONS = {"you": "u", "tomorrow": "tmrw", "please": "pls", "thanks": "thx", "weekend": "wknd"}


def _normalize(text):
    return " ".join((text or "").lower().split())


# Ordered (normalized template, clause) pairs used to build summaries from transcript text
_CLAUSES = [
    (_normalize(text), clause)
    for lang in TEMPLATES.values()
    for pool in lang.values()
    for text, clause in pool
]


def templates_for(lang, category):
    return [text for text, _ in TEMPLATES[lang][category]]


def contains_label_leak(text):
    lowered = (text or "").lower()
    return any(term in lowered for term in LABEL_LEAK_TERMS)


def summarize_call(transcript_text):
    """Neutral, model-style summary of a call. Describes what was said, never the category."""
    text = _normalize(transcript_text)
    if not text:
        return "Call connected but no conversation was captured."

    clauses = []
    for template, clause in _CLAUSES:
        if template in text and clause not in clauses:
            clauses.append(clause)

    noisy = any(marker in text for marker in NOISE_MARKERS)

    if clauses:
        joined = clauses[0] if len(clauses) == 1 else ", ".join(clauses[:-1]) + " and " + clauses[-1]
        summary = f"Caller {joined}."
        if noisy:
            summary += " Parts of the audio were unclear."
        return summary
    if noisy:
        return "Call audio was mostly unclear. The caller mentioned a property but no clear request was captured."
    return "Caller discussed a property inquiry."


def add_sms_noise(text, rng):
    """Realistic SMS noise: lowercase, dropped punctuation, abbreviations, and a dropped letter."""
    words = re.sub(r"[?.!,']", "", text.lower()).split()
    words = [ABBREVIATIONS.get(w, w) for w in words]
    long_words = [i for i, w in enumerate(words) if len(w) > 4]
    if long_words:
        i = rng.choice(long_words)
        pos = rng.randrange(1, len(words[i]) - 1)
        words[i] = words[i][:pos] + words[i][pos + 1:]
    noisy = " ".join(words)
    if not noisy or noisy == text:
        noisy = (text[:-1] or text).lower()
    return noisy