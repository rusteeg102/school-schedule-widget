// School Schedule · 11.1 · Берёзовая, 1
// Add this file as a new script in Scriptable on iPhone.

const FEED_URL = "https://rusteeg102.github.io/school-schedule-widget/data.json";
const SCHOOL_PAGE = "https://co-kudrovo-r41.gosweb.gosuslugi.ru/glavnoe/raspisanie/";
const CACHE_FILE = "school-schedule-11-1.json";

const fm = FileManager.local();
const cachePath = fm.joinPath(fm.documentsDirectory(), CACHE_FILE);

async function loadDay() {
  try {
    const req = new Request(FEED_URL);
    req.timeoutInterval = 20;
    const json = await req.loadJSON();
    if (!json || !Array.isArray(json.lessons)) throw new Error("В ответе нет списка уроков");
    fm.writeString(cachePath, JSON.stringify(json));
    return json;
  } catch (e) {
    if (fm.fileExists(cachePath)) return JSON.parse(fm.readString(cachePath));
    throw e;
  }
}

function localISODate(date = new Date()) {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, "0");
  const d = String(date.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function activeLesson(lesson, day) {
  if (day.date !== localISODate() || !lesson.start || !lesson.end) return false;
  const now = new Date();
  const [sh, sm] = lesson.start.split(":").map(Number);
  const [eh, em] = lesson.end.split(":").map(Number);
  const current = now.getHours() * 60 + now.getMinutes();
  return current >= sh * 60 + sm && current < eh * 60 + em;
}

function russianDate(isoDate) {
  const [year, month, day] = isoDate.split("-").map(Number);
  const date = new Date(year, month - 1, day);
  const formatter = new DateFormatter();
  formatter.locale = "ru_RU";
  formatter.dateFormat = "EEEE, d MMMM";
  return formatter.string(date);
}

function addLesson(widget, lesson, day) {
  const active = activeLesson(lesson, day);
  const row = widget.addStack();
  row.layoutHorizontally();
  row.centerAlignContent();
  row.spacing = 4;
  row.setPadding(2, 5, 2, 5);
  row.cornerRadius = 9;
  if (active) {
    row.borderColor = Color.green();
    row.borderWidth = 2;
    row.backgroundColor = new Color("30B566", 0.14);
  }

  const num = row.addText(lesson.number === 0 ? "КЧ" : String(lesson.number));
  num.font = Font.semiboldSystemFont(11);
  num.textColor = Color.gray();
  num.minimumScaleFactor = 0.8;

  const title = row.addText(lesson.subject || "Урок");
  title.font = Font.mediumSystemFont(10);
  title.lineLimit = 1;
  title.minimumScaleFactor = 0.65;
  if (lesson.substitution) {
    const replacement = row.addText("замена");
    replacement.font = Font.boldSystemFont(8);
    replacement.textColor = Color.orange();
    replacement.lineLimit = 1;
  }

  row.addSpacer();
  if (lesson.start && lesson.end) {
    const time = row.addText(`${lesson.start}–${lesson.end}`);
    time.font = Font.systemFont(8);
    time.textColor = Color.gray();
    time.lineLimit = 1;
  }
  if (lesson.room) {
    const room = row.addText(lesson.room);
    room.font = Font.systemFont(8);
    room.textColor = lesson.roomHighlighted ? Color.orange() : Color.gray();
    room.lineLimit = 1;
    room.minimumScaleFactor = 0.75;
  }
}

function buildWidget(day) {
  const widget = new ListWidget();
  widget.setPadding(8, 10, 7, 10);
  widget.spacing = 1;
  widget.refreshAfterDate = new Date(Date.now() + 30 * 60 * 1000);
  widget.url = SCHOOL_PAGE;

  const heading = widget.addStack();
  heading.layoutHorizontally();
  heading.centerAlignContent();
  const title = heading.addText("ШКОЛА · 11.1");
  title.font = Font.boldSystemFont(10);
  title.textColor = Color.gray();
  title.lineLimit = 1;
  heading.addSpacer();
  const location = heading.addText("Берёзовая, 1");
  location.font = Font.systemFont(9);
  location.textColor = Color.gray();
  location.lineLimit = 1;

  const date = widget.addText(russianDate(day.date));
  date.font = Font.boldSystemFont(15);
  date.lineLimit = 1;
  widget.addSpacer(2);

  const family = config.widgetFamily || "medium";
  const maxRows = family === "small" ? 3 : family === "large" ? 8 : 7;
  const lessons = day.lessons.slice(0, maxRows);
  if (!lessons.length) {
    const empty = widget.addText("Уроков нет");
    empty.font = Font.systemFont(12);
    empty.textColor = Color.gray();
  } else {
    for (const lesson of lessons) addLesson(widget, lesson, day);
    if (day.lessons.length > lessons.length) {
      const more = widget.addText(`ещё ${day.lessons.length - lessons.length} уроков`);
      more.font = Font.systemFont(9);
      more.textColor = Color.gray();
    }
  }
  return widget;
}

try {
  const day = await loadDay();
  const widget = buildWidget(day);
  if (config.runsInWidget) {
    Script.setWidget(widget);
  } else {
    await widget.presentMedium();
  }
} catch (e) {
  const widget = new ListWidget();
  widget.setPadding(14, 14, 14, 14);
  const message = widget.addText("Не удалось загрузить расписание");
  message.font = Font.mediumSystemFont(13);
  message.textColor = Color.red();
  const hint = widget.addText(String(e));
  hint.font = Font.systemFont(9);
  hint.textColor = Color.gray();
  if (config.runsInWidget) Script.setWidget(widget);
  else await widget.presentSmall();
}

Script.complete();
