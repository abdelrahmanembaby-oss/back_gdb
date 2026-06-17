import string

user_friendly_error_msg = "Sorry, I'm having trouble generating a response right now. Please try again in a moment."

introduction_msg = """
Hello! I’m **GriidAi** — your spatial thinking partner.\n
From **massive raster datasets** to **layered vector analytics**, I turn GIS complexity into simple, guided, **AI-powered workflows**.\n
No code, just prompts.\n
We believe **spatial intelligence** should be **fast, accessible, and intuitive** — not just for experts, but for everyone.\n
👉 Try uploading a file or start with a **sample prompt**.
"""


# Greetings and small talk
GREETINGS = [
    "hi",
    "hello",
    "hey",
    "hey there",
    "hiya",
    "yo",
    "sup",
    "what's up",
    "good morning",
    "good afternoon",
    "good evening",
    "good day",
    "greetings",
    "how are you",
    "how are you doing",
    "how do you do",
    "how's it going",
    "how are things",
    "how have you been",
    "nice to meet you",
    "pleased to meet you",
    "glad to meet you",
    "good to see you",
    "long time no see",
    "what’s new",
    "what’s going on",
    "yo bro",
    "hi bot",
    "hello bot",
    "hi there",
    "hello there",
    "hey assistant",
    "hi assistant",
    "hello assistant",
]

# Identity / "who are you" / "what do you do" type queries
IDENTITY_QUERIES = [
    "who are you",
    "who r u",
    "who is this",
    "what are you",
    "what r u",
    "what do you do",
    "what can you do",
    "what are your abilities",
    "what are your skills",
    "what are your functions",
    "what's your job",
    "what is your purpose",
    "what's your purpose",
    "what is your role",
    "what's your role",
    "what is your name",
    "what's your name",
    "tell me your name",
    "tell me about yourself",
    "introduce yourself",
    "can you introduce yourself",
    "describe yourself",
    "explain who you are",
    "explain what you are",
    "what are you supposed to be",
    "what are you supposed to do",
    "who made you",
    "who created you",
    "who built you",
    "who designed you",
    "who developed you",
    "who trained you",
    "who is your creator",
    "who is your developer",
    "are you human",
    "are you a bot",
    "are you ai",
    "are you an ai",
    "are you a human or ai",
    "are you a machine",
    "are you real",
    "what kind of ai are you",
    "what kind of bot are you",
    "what assistant are you",
    "what is this assistant",
    "what are you capable of",
    "what can i ask you",
    "what kind of system are you",
    "what system is this",
    "what are you doing here",
    "who am i talking to",
    "who am i chatting with",
    "who is talking to me",
    "who is responding",
    "who is replying",
    "what is this chat",
    "what is this service",
    "what is your job",
    "what is your task",
    "what do you know",
    "what is your specialization",
    "what kind of tool are you",
    "what platform are you",
    "what type of agent are you",
    "who runs you",
    "who operates you",
    "why were you made",
    "why are you here",
    "what do you represent",
    "who is behind you",
]

# Combined list (for quick matching)
SMALL_TALK_PHRASES = GREETINGS + IDENTITY_QUERIES


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, and normalize whitespace."""
    text = text.lower()
    text = text.translate(str.maketrans("", "", string.punctuation))
    text = " ".join(text.split())  # normalize multiple spaces
    return text


def is_small_talk(message: str) -> bool:
    """Check if the message exactly matches one of the small talk phrases after normalization.

    Args:
        message (str): The user input message.
        phrases (List[str]): List of allowed small talk / identity phrases.

    Returns:
        bool: True if message is an exact small talk phrase.
    """
    normalized_msg = normalize_text(message)
    normalized_phrases = [normalize_text(p) for p in SMALL_TALK_PHRASES]
    return normalized_msg in normalized_phrases
