"""Publish the quick-commands help article to telegra.ph.

Runs on a GitHub runner (the only place with telegra.ph access from this
project): quick-help.yml dispatches it and the page URL lands in the log.
"""

import json

import requests

API = "https://api.telegra.ph"


def a(text, href):
    return {"tag": "a", "attrs": {"href": href}, "children": [text]}


def b(text):
    return {"tag": "strong", "children": [text]}


def p(*children):
    return {"tag": "p", "children": list(children)}


def h(text):
    return {"tag": "h3", "children": [text]}


def code(text):
    return {"tag": "pre", "children": [text]}


CONTENT = [
    p("Быстрые команды — это короткие сообщения с точкой в начале. "
      "Бот принимает их в личке и в чатах бизнес-аккаунта, к которому "
      "он подключён, отвечает одной статус-строкой и в конце пишет "
      "только итог: ", b("Отправлено: N/M"), "."),
    p("Доступны с активной подпиской. Формат: ",
      code(".<команда> <ссылка|@username> [причина]")),

    h("Причины"),
    p("Причину можно указать последним словом: ", code("spam"), ", ",
      code("fraud"), ", ", code("violence"), ", ", code("porn"), ", ",
      code("child"), ", ", code("drugs"), ", ", code("personal"), ", ",
      code("fake"), ", ", code("other"), ". По умолчанию ", code("spam"), "."),

    h(".snos — авто"),
    p("Скаут цели и лучшая комбинация методов: контент-жалоба, "
      "аккаунт-сигнал и блок за одно подключение."),
    code(".snos https://t.me/channel/123 drugs\n.snos @username"),

    h(".web — web support"),
    p("Прямая жалоба в форму поддержки."),
    code(".web @username fraud"),

    h(".mail — письма"),
    p("SMTP-атака письмами на abuse-адреса Telegram."),
    code(".mail @username"),

    h(".dsa — DSA"),
    p("Жалоба через DSA-форму."),
    code(".dsa https://t.me/channel/123 porn"),

    h(".channel — жалобы на канал"),
    p("Репорты по каналу или по конкретному посту, если в ссылке есть номер."),
    code(".channel t.me/somechannel"),

    h(".account / .strike — аккаунт"),
    p("Сигнал по аккаунту: reportPeer + block. ", code(".strike"),
      " — тот же метод, короткий алиас."),
    code(".account @username\n.strike @username"),

    h(".bot — жалоба на бота"),
    p("Цель — бот: ", code("@username"), " или ссылка."),
    code(".bot @some_bot"),

    h(".reg — регуляторы"),
    p("Жалоба в государственные регуляторы. Без кода — все площадки, "
      "с кодом — одна: ", code("de"), ", ", code("ju"), ", ", code("fs"),
      ", ", code("at"), ", ", code("ch"), ", ", code("uk"), ", ",
      code("fr"), ". ", code("all"), " — все явно."),
    code(".reg de @username\n.reg all t.me/channel/123\n.reg @username"),

    h(".help"),
    p("Короткая справка по командам."),

    h("Что ещё стоит знать"),
    p("В бизнес-чате цель можно не писать: если написать просто ",
      code(".snos"), ", бот возьмёт собеседника этого чата."),
    p("Ссылка с номером сообщения бьёт ровно в него: ",
      code(".snos t.me/channel/123"), " — жалоба на пост 123, а не на "
      "последние посты канала."),
    p("Статус меняется на месте: анимация, затем итог. Без длинных логов."),
    p("Бот: ", a("@testingfgdsbot", "https://t.me/testingfgdsbot"),
      " · Поддержка: ", a("@eraser_support", "https://t.me/eraser_support")),
]


def main() -> None:
    acc = requests.post(f"{API}/createAccount",
                        data={"short_name": "archv3",
                              "author_name": "Arch V3"},
                        timeout=(6, 25)).json()["result"]
    page = requests.post(
        f"{API}/createPage",
        data={"access_token": acc["access_token"],
              "title": "Быстрые команды Arch V3",
              "author_name": "Arch V3",
              "content": json.dumps(CONTENT, ensure_ascii=False)},
        timeout=(6, 25)).json()["result"]
    print("TELEGRAPH_URL:", page["url"], flush=True)


if __name__ == "__main__":
    main()
