# TalpiChat bridge – Telegram ↔ Copilot Studio

גשר שמחבר בוט טלגרם (או ממשק ווב / סקריפט) לסוכן **TalpiChat** ב-Copilot Studio, שעונה מתוך פורטל SharePoint של תכנית תלפיות. אפשר לחבר כמה סוכנים (של משתמשי Microsoft שונים), והגשר מחלק ביניהם את השאלות.

## איך זה עובד

```
טלגרם / ui / ask.py
        │  שאלה
        ▼
   relay.py  ── תור (queue.json)
        │  /pending.rss?agent=<name>          ◄── Power Automate flow של כל סוכן (כל 10 שניות)
        │                                          └─► "TELEGRAM_POLL <id>" לסוכן ב-Copilot Studio
        │  /mcp  get_next_question / send_answer ◄── הסוכן (custom connector, x-api-key)
        ▼
   תשובה ← reply בטלגרם לצ'אט ולהודעה המקוריים
```

- Copilot לא נקרא מבחוץ: הסוכן **מושך** את השאלה בכלי MCP ומחזיר תשובה בכלי MCP. ה-flow רק "מעיר" אותו.
- Power Automate ו-Copilot בענן, הגשר על המחשב, ולכן יש **מנהרה** (devtunnel, או cloudflared כגיבוי) שנותנת לגשר כתובת ציבורית.
- כל הודעה היא שאלה נפרדת בתור עם `chat_id`/`msg_id`, והתשובה חוזרת לפי מזהה השאלה – כך כמה אנשים שואלים במקביל בלי ערבוב.
- **שיחה:** כל צ'אט בטלגרם "שייך" לסוכן אחד, וכל ההודעות שלו הולכות אליו. עם כל שאלה הסוכן מקבל את 3 השאלות והתשובות הקודמות באותה שיחה, כדי להבין שאלות המשך ("ובשנה ב'?"). אחרי שעה בלי הודעות, או בפקודה `/new`, מתחילה שיחה חדשה. אם הסוכן של השיחה נפל או לא עונה, סוכן אחר ממשיך אותה עם אותו הקשר.

## התקנה והפעלה (Windows)

1. `copy .env.example .env` ולמלא לפחות `RELAY_API_KEY` (ולטלגרם: `TELEGRAM_BOT_TOKEN`, `ALLOWED_TELEGRAM_IDS`).
2. לחיצה כפולה על `start.bat`: מתקין את `requirements.txt`, מתקין ומחבר `devtunnel` (פעם אחת, עם חשבון העבודה) ומריץ `relay.py --replace`.
3. **הגדרה חד-פעמית ב-Power Platform** – בהפעלה הראשונה יופיע באנר "NEW address":
   - Custom connector "TalpiChat relay" → Host = הכתובת שהודפסה.
   - Flow "Recurring Copilot Trigger" → RSS = `<כתובת>/pending.rss`.
   מההפעלה הבאה תופיע "Same address as last time". אם הכתובת ב-Power Platform שונה מזו של הגשר – אף שאלה לא נענית.

ממשק ניהול: `http://localhost:8000/ui?key=<RELAY_API_KEY>` – התור, התשובות, זמן מענה (מ"נאספה" עד "נענתה"), והמצב של כל סוכן.

## כמה סוכנים במקביל

`python add_agent.py agent2 "שם"` מוסיף סוכן ל-`agents.json` ויוצר לו מפתח ב-`.env` (לא מודפס). ה-flow שלו קורא `/pending.rss?agent=agent2`. כל שאלה הולכת לסוכן אחד, העומס מתחלק בין הסוכנים המחוברים, ושאלה שסוכן לא אסף תוך 90 שניות עוברת לאחר. פירוט מלא: [docs/AGENTS.md](docs/AGENTS.md).

## מבנה

| קובץ | תפקיד |
|---|---|
| `relay.py` | הגשר: תור, שרת MCP, RSS, טלגרם, מנהרה, חלוקה בין סוכנים, סינון קישורים לתיקיות אישיות |
| `ui.html` | ממשק הניהול |
| `start.bat` | התקנה והפעלה |
| `add_agent.py` | הוספת סוכן והצגת הכתובות לכל סוכן |
| `.env.example`, `agents.example.json` | תבניות להגדרות (הקבצים האמיתיים לא ב-git) |
| `tools/ask.py` | שליחת CSV של שאלות וקבלת תשובות (`python tools\ask.py q.csv --out r.csv`, עמודות `id,question,expected_file`) |
| `tools/selftest.py` | מתחזה לסוכן – בדיקת הגשר בלי Copilot |
| `tools/tg_diag.py` | אבחון חיבור ל-api.telegram.org (בלי להדפיס את הטוקן) |
| `tests/` | בדיקות עם סוכנים מדומים: חלוקת עומס (`multi_agent_test.py`) ושיחות (`conversation_test.py`). הרצה: `tests\run_tests.bat` |
| `docs/` | `AGENTS.md` (כמה סוכנים), `TELEGRAM_NOTES.md` (הגדרת טלגרם ותקלות) |

קבצים שנוצרים בזמן ריצה ולא נכנסים ל-git: `.env`, `agents.json`, `queue.json`, `relay.log`, `tunnel_url.txt`, `devtunnel_id.txt`.

## הנחיות מערכת להערכה

מזהה שאלה עם סיומת כמו `_SPD2` מוסיף לשאלה את הטקסט המתאים מ-`PROMPTS_FILE` (ברירת מחדל `..\copilot_eval\system_prompts.json`). בנוסף, לכל שאלה מצורפת הנחיה קבועה (`INSTRUCTION` ב-`relay.py`): לענות רק מהפורטל, לצרף קישורים, לא לשאול שאלות המשך ולא להשתמש בתיקיות אישיות.

## כשלא עונים

הגשר בודק את השרשרת ומתריע בטרמינל:
- **"Power Automate has not read this relay"** – ב-flow כתובת ישנה, או שה-flow כבוי.
- **"the flow sees them, but the agent is not fetching them"** – ב-connector כתובת ישנה, או שהסוכן/הטריגר כבוי.
- **"Check OK"** – החוליה עובדת.
- טלגרם לא מתחבר: `python tools\tg_diag.py`.

## אבטחה ופרטיות

- `/mcp`, `/ui`, `/api` דורשים `RELAY_API_KEY` (או מפתח סוכן – רק ל-`/mcp`). פתוחים רק `/health` ו-`/pending.rss`, בלי טקסט של שאלות.
- טוקן הטלגרם והמפתחות מוסתרים מכל שורת לוג.
- טלגרם משרת רק את `ALLOWED_TELEGRAM_IDS`.
- קישורים ל-OneDrive אישי ולתיקיות אישיות נמחקים מכל תשובה (`PERSONAL_URL_PATTERNS`).
- שאלה שנלקחה ולא נענתה תוך 5 דקות חוזרת לתור.
