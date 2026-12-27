"""Zero-manual personal ledger engine for wechat-cli.

Merges WeChat Pay vouchers (``gh_3dfda90e39d6``) with bank official account transaction
alerts from ``biz_message_*.db``, deduplicates cross-source card charges, strictly
separates internal self-transfers from real income/expense, deducts refunds for net
spending, and supports local 0600 override rules at ``~/.config/wechat-cli/ledger_rules.json``.
"""

from __future__ import annotations

import calendar
import csv
import datetime as dt
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig
from .db import WeChatStore, decompress_content, open_readonly_db
from .parsers import extract_amount, parse_biz_record, parse_pay_record
from .queries import WECHAT_PAY_USERNAME, QueryError, format_timestamp, parse_time_bound
from .sms_bank import DEFAULT_MAC_SMS_DB, read_bank_sms_entries

DEFAULT_LEDGER_RULES_PATH = Path("~/.config/wechat-cli/ledger_rules.json")
DEDUP_WINDOW_SECONDS = 180
SELF_TRANSFER_PAIR_WINDOW_SECONDS = 1800  # 30 minutes for cross-card same-amount self-transfer pairing
REFUND_LOOKBACK_SECONDS = 30 * 86400  # 30 days lookback to pair refunds with original expenses

# Built-in taxonomy (clear, exhaustive, human-readable)
EXPENSE_CATEGORIES: tuple[str, ...] = (
    "餐饮",
    "交通出行",
    "购物日用",
    "学习与资料",
    "数码与订阅",
    "旅行住宿",
    "文娱休闲",
    "生活缴费",
    "医疗健康",
    "人情礼金",
    "支付宝快捷/未细分银行扣款",
    "其他支出",
)

INCOME_CATEGORIES: tuple[str, ...] = (
    "工资薪酬",
    "兼职劳务",
    "报销与退税",
    "转账与红包收入",
    "理财与利息",
    "其他收入",
)

TRANSFER_CATEGORIES: tuple[str, ...] = (
    "零钱提现/充值",
    "零钱通/理财划转",
    "信用卡还款",
    "本人账户互转",
    "其他内部划转",
)

REFUND_CATEGORIES: tuple[str, ...] = ("消费退款",)

CHANNEL_LABELS: dict[str, str] = {
    "wechat_balance": "微信零钱",
    "wechat_bank_card": "微信绑卡",
    "alipay": "支付宝快捷",
    "apple_pay": "Apple Pay",
    "bank_card": "银行卡",
    "other": "其他渠道",
}

# Known Chinese bank official accounts (explicitly excludes telecoms, recruitment, news/research)
_BANK_BRANDS: tuple[tuple[str, str], ...] = (
    ("工商银行", "工商银行"),
    ("工银", "工商银行"),
    ("招商银行", "招商银行"),
    ("招行", "招商银行"),
    ("掌上生活", "招商银行信用卡"),
    ("建设银行", "建设银行"),
    ("建行", "建设银行"),
    ("农业银行", "农业银行"),
    ("农行", "农业银行"),
    ("中国银行", "中国银行"),
    ("交通银行", "交通银行"),
    ("中信银行", "中信银行"),
    ("中信信用卡", "中信银行信用卡"),
    ("浦发银行", "浦发银行"),
    ("兴业银行", "兴业银行"),
    ("民生银行", "民生银行"),
    ("光大银行", "光大银行"),
    ("华夏银行", "华夏银行"),
    ("广发银行", "广发银行"),
    ("平安银行", "平安银行"),
    ("邮储银行", "邮储银行"),
    ("微众银行", "微众银行"),
    ("网商银行", "网商银行"),
    ("北京银行", "北京银行"),
    ("上海银行", "上海银行"),
    ("宁波银行", "宁波银行"),
    ("江苏银行", "江苏银行"),
    ("南京银行", "南京银行"),
    ("杭州银行", "杭州银行"),
)

_NON_BANK_ACCOUNT_EXCLUDE: tuple[str, ...] = (
    "招聘",
    "证券",
    "基金",
    "期货",
    "保险",
    "研究",
    "亚洲开发银行",
    "世界银行",
    "知识银行",
    "移动",
    "联通",
    "电信",
    "充电",
)

_BANK_ALERT_TITLE_HINTS: tuple[str, ...] = (
    "交易提醒",
    "动账提醒",
    "动账通知",
    "账户变动",
    "消费提醒",
    "消费通知",
    "刷卡提醒",
    "入账提醒",
    "入账通知",
    "出账提醒",
    "扣款提醒",
    "扣款通知",
    "转账提醒",
    "转账通知",
    "还款提醒",
    "还款通知",
    "账务变动",
    "资金变动",
    "交易通知",
)

_BANK_ALERT_FIELD_HINTS: tuple[str, ...] = (
    "交易金额",
    "消费金额",
    "入账金额",
    "支出金额",
    "发生额",
    "账户余额",
    "可用余额",
    "当前余额",
    "交易类型",
    "交易卡号",
)

_PAY_NON_TX_TITLE_PATTERNS: tuple[str, ...] = (
    "记账日报",
    "记账月报",
    "记账周报",
    "账单汇总",
    "先享后付",
    "积分成功通知",
    "积分服务开通",
    "优惠券",
    "优惠即将过期",
    "立减活动",
    "汇率优惠卡",
    "可使用还款服务",
    "关闭一项自动续费",
    "开通一项自动续费",
    "功能关闭通知",
    "开通成功通知",
    "红包退款发起通知",
    "转入零钱通，假期享收益",
    "零钱通转入提醒",
)

_EXPENSE_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Specific sub-domain matches run before generic platform catch-alls (e.g. 美团买药/单车/酒店/闪购 before 美团)
    (
        "医疗健康",
        (
            "就医支付凭证",
            "美团买药",
            "叮当快药",
            "京东健康",
            "阿里健康",
            "医院",
            "诊所",
            "药房",
            "药店",
            "大药房",
            "医药",
            "医保",
            "挂号",
            "门诊",
            "体检",
            "口腔",
            "牙科",
            "眼科",
            "中医",
            "康复",
            "医疗",
            "卫生院",
            "疫苗",
            "pharmacy",
            "clinic",
            "hospital",
        ),
    ),
    (
        "交通出行",
        (
            "滴滴",
            "高德打车",
            "美团打车",
            "美团单车",
            "花小猪",
            "曹操出行",
            "T3出行",
            "享道出行",
            "神州专车",
            "打车",
            "出租车",
            "网约车",
            "地铁",
            "港铁",
            "MTR",
            "公交",
            "北京一卡通",
            "交通一卡通",
            "公交一卡通",
            "市政交通一卡通",
            "八达通",
            "Octopus",
            "乘车码",
            "12306",
            "铁路",
            "高铁",
            "火车票",
            "航空",
            "机票",
            "国航",
            "东航",
            "南航",
            "海航",
            "春航",
            "吉祥航空",
            "深圳航空",
            "厦门航空",
            "国泰航空",
            "airline",
            "airways",
            "机场",
            "哈啰",
            "青桔",
            "共享单车",
            "叮叮充电",
            "充电桩",
            "万桩",
            "特来电",
            "星星充电",
            "电瓶车充电",
            "加油",
            "中石化",
            "中石油",
            "停车",
            "ETC",
            "高速",
            "轮渡",
            "渡轮",
            "transit",
            "metro",
            "uber",
        ),
    ),
    (
        "数码与订阅",
        (
            "续费凭证",
            "自动续费",
            "App Store",
            "Apple Store",
            "Apple.com",
            "Apple Music",
            "Apple One",
            "iCloud",
            "OpenAI",
            "ChatGPT",
            "Claude",
            "Anthropic",
            "Cursor",
            "GitHub",
            "Cloudflare",
            "Vercel",
            "腾讯云",
            "阿里云",
            "华为云",
            "AWS",
            "Google",
            "Microsoft",
            "Notion",
            "WPS",
            "百度网盘",
            "夸克网盘",
            "阿里云盘",
            "域名",
            "服务器",
            "VPS",
            "软件",
            "会员订阅",
            "数码",
            "电子",
            "键盘",
            "鼠标",
            "耳机",
            "充电器",
            "数据线",
            "小米之家",
            "华为授权",
            "联想",
            "戴尔",
        ),
    ),
    (
        "旅行住宿",
        (
            "携程",
            "去哪儿",
            "同程",
            "飞猪",
            "爱彼迎",
            "Airbnb",
            "途家",
            "酒店",
            "hotel",
            "resort",
            "hostel",
            "agoda",
            "booking.com",
            "民宿",
            "宾馆",
            "旅馆",
            "亚朵",
            "全季",
            "汉庭",
            "华住",
            "如家",
            "锦江",
            "万豪",
            "希尔顿",
            "洲际",
            "迪士尼",
            "环球影城",
            "景区",
            "门票",
            "旅游",
            "签证",
            "博物馆",
            "动物园",
            "海洋馆",
        ),
    ),
    (
        "学习与资料",
        (
            "书店",
            "图书",
            "当当",
            "孔夫子",
            "文具",
            "打印",
            "复印",
            "图文",
            "课程",
            "培训",
            "考试",
            "报名费",
            "四六级",
            "雅思",
            "托福",
            "GRE",
            "考研",
            "知网",
            "论文",
            "教材",
            "学费",
            "教育",
            "得到",
            "极客时间",
            "慕课",
            "Coursera",
            "bookstore",
        ),
    ),
    (
        "文娱休闲",
        (
            "电影",
            "影城",
            "影院",
            "cinema",
            "multiplex",
            "猫眼",
            "淘票票",
            "大麦",
            "演唱会",
            "话剧",
            "音乐会",
            "QQ音乐",
            "网易云音乐",
            "Spotify",
            "哔哩哔哩",
            "B站",
            "bilibili",
            "爱奇艺",
            "腾讯视频",
            "优酷",
            "芒果TV",
            "Steam",
            "Nintendo",
            "PlayStation",
            "Xbox",
            "游戏",
            "KTV",
            "桌游",
            "剧本杀",
            "密室",
            "羽毛球",
            "乒乓球",
            "篮球",
            "游泳",
            "健身",
            "台球",
            "网球",
            "体育馆",
            "球馆",
            "盲盒",
            "泡泡玛特",
            "漫画",
            "小说",
        ),
    ),
    (
        "生活缴费",
        (
            "中国移动",
            "北京移动",
            "中国联通",
            "中国电信",
            "话费",
            "手机充值",
            "流量",
            "宽带",
            "电费",
            "水费",
            "燃气",
            "暖气",
            "供暖",
            "物业",
            "房租",
            "租金",
            "水电",
            "校园网",
            "生活缴费",
            "国家电网",
            "自来水",
        ),
    ),
    (
        "购物日用",
        (
            "京东",
            "淘宝",
            "天猫",
            "拼多多",
            "唯品会",
            "得物",
            "小红书购物",
            "抖音电商",
            "超市",
            "便利店",
            "7-11",
            "7-ELEVEN",
            "罗森",
            "全家",
            "盒马",
            "山姆",
            "物美",
            "超市发",
            "便利蜂",
            "好特卖",
            "奥乐齐",
            "永辉",
            "沃尔玛",
            "大润发",
            "胖东来",
            "美团闪购",
            "美团买菜",
            "小象超市",
            "叮咚买菜",
            "屈臣氏",
            "万宁",
            "无印良品",
            "MUJI",
            "优衣库",
            "名创优品",
            "迪卡侬",
            "宜家",
            "IKEA",
            "闲鱼",
            "转转",
            "微信小店",
            "顺丰",
            "菜鸟",
            "快递",
            "丰巢",
            "海乐生活",
            "洗衣",
            "理发",
            "美发",
            "充电宝",
            "怪兽充电",
            "街电",
            "来电科技",
            "小电科技",
            "日用",
            "百货",
            "商贸",
            "商城",
            "服饰",
            "鞋",
            "服装",
            "化妆品",
            "护肤",
            "美妆",
            "水果",
            "生鲜",
            "鲜丰",
            "百果园",
            "supermarket",
        ),
    ),
    (
        "餐饮",
        (
            "美团外卖",
            "美团",
            "大众点评",
            "饿了么",
            "餐饮",
            "餐厅",
            "饭店",
            "食堂",
            "酒家",
            "酒楼",
            "茶楼",
            "餐吧",
            "大排档",
            "咖啡",
            "茶饮",
            "奶茶",
            "麦当劳",
            "肯德基",
            "汉堡王",
            "必胜客",
            "星巴克",
            "瑞幸",
            "库迪",
            "霸王茶姬",
            "喜茶",
            "奈雪",
            "蜜雪冰城",
            "茶百道",
            "古茗",
            "一点点",
            "海底捞",
            "西贝",
            "萨莉亚",
            "吉野家",
            "和府捞面",
            "遇见小面",
            "面馆",
            "拉面",
            "米线",
            "粉面",
            "螺蛳粉",
            "酸辣粉",
            "麻辣烫",
            "冒菜",
            "串串",
            "烧烤",
            "火锅",
            "烤肉",
            "寿司",
            "日料",
            "韩餐",
            "披萨",
            "汉堡",
            "轻食",
            "沙拉",
            "烘焙",
            "面包",
            "好利来",
            "味多美",
            "鲍师傅",
            "巴黎贝甜",
            "稻香村",
            "泸溪河",
            "甜品",
            "蛋糕",
            "冰淇淋",
            "酸奶",
            "饮品",
            "小吃",
            "快餐",
            "美食",
            "食府",
            "料理",
            "饺子",
            "馄饨",
            "包子",
            "早点",
            "早餐",
            "夜宵",
            "牛肉面",
            "盖饭",
            "拌饭",
            "炸鸡",
            "卤味",
            "烤鱼",
            "小龙虾",
            "咖啡馆",
            "restaurant",
            "bakery",
            "cafe",
            "coffee",
            "starbucks",
            "luckin",
            "kfc",
            "mcdonald",
        ),
    ),
    (
        "人情礼金",
        (
            "亲属卡",
            "微信红包",
            "发红包",
            "转账",
            "鲜花",
            "花店",
            "礼物",
            "礼品",
            "伴手礼",
            "随礼",
            "礼金",
            "喜糖",
            "公益",
            "捐赠",
        ),
    ),
)

_TRANSFER_BUILTIN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "零钱提现/充值",
        (
            "零钱提现",
            "提现到银行卡",
            "提现到账",
            "提现成功",
            "零钱充值",
            "充值到零钱",
            "银行卡充零钱",
            "财付通提现",
        ),
    ),
    (
        "零钱通/理财划转",
        (
            "零钱通",
            "理财通",
            "余额宝",
            "朝朝宝",
            "活钱+",
            "基金申购",
            "基金赎回",
            "理财申购",
            "理财赎回",
            "转入理财",
            "转出理财",
            "定期转活期",
            "活期转定期",
            "银证转账",
        ),
    ),
    (
        "信用卡还款",
        (
            "信用卡还款",
            "还信用卡",
            "信用卡自动还款",
            "账单还款",
            "偿还信用卡",
            "花呗还款",
            "白条还款",
        ),
    ),
    (
        "本人账户互转",
        (
            "本人账户",
            "同名转账",
            "同名互转",
            "自己转自己",
            "内部划转",
        ),
    ),
)

_INCOME_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("工资薪酬", ("工资", "薪资", "薪金", "代发", "奖金", "年终奖", "发薪", "薪酬")),
    ("兼职劳务", ("兼职", "劳务", "课时", "讲课", "家教", "稿费", "咨询费", "助教", "核桃")),
    ("报销与退税", ("报销", "退税", "补贴", "津贴", "补助", "奖学金", "助学金")),
    ("理财与利息", ("利息", "结息", "分红", "收益", "返现", "活动奖励", "红包奖励", "立减金")),
    ("转账与红包收入", ("收款到账", "二维码收款", "个人收款", "群收款", "红包", "转入", "转账")),
)

_CARD_LAST4_RE = re.compile(
    r"(?:尾号|储蓄卡|借记卡|信用卡|银行卡|卡号|账户)\s*[*（(\[]*\s*(\d{4})\s*[)）\]]*"
)
_STAR_LAST4_RE = re.compile(r"\*{2,}(\d{4})\b")
_SIGNED_AMOUNT_RE = re.compile(
    r"(?P<sign>[+\-])?\s*(?P<cur>￥|¥|RMB|CNY|USD|\$|HK\$|HKD|EUR|€|GBP|£|JPY|人民币)?\s*(?P<num>\d[\d,]*(?:\.\d{1,2})?)\s*(?:元)?"
)
_DT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?"), "ymd_hms"),
    (re.compile(r"(\d{1,2})[-/月](\d{1,2})日?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?"), "md_hms"),
)


@dataclass(frozen=True)
class LedgerRules:
    """User-local ledger override rules loaded from ~/.config/wechat-cli/ledger_rules.json."""

    path: Path
    exists: bool = False
    mode_ok: bool = True
    mode_octal: str | None = None
    include_sms: bool | None = None
    sms_db_path: Path | None = None
    self_names: tuple[str, ...] = ()
    self_cards: tuple[str, ...] = ()
    transfer_keywords: tuple[str, ...] = ()
    merchant_category_overrides: dict[str, Any] = field(default_factory=dict)
    income_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)
    ignore_keywords: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def discover_ledger_rules_path(explicit: str | None = None) -> Path:
    """Resolve path to ledger_rules.json (CLI override > env > default 0600 path)."""
    raw = explicit or os.environ.get("WECHAT_CLI_LEDGER_RULES") or str(DEFAULT_LEDGER_RULES_PATH)
    return Path(raw).expanduser()


def load_ledger_rules(rules_path: Path | None = None) -> LedgerRules:
    """Load optional user-local ledger rules without ever writing or failing on missing file."""
    path = (rules_path or discover_ledger_rules_path()).expanduser()
    if not path.is_file():
        return LedgerRules(path=path, exists=False)

    warnings: list[str] = []
    mode_ok = True
    mode_octal: str | None = None
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        mode_octal = f"0o{mode:03o}"
        if mode & 0o077:
            mode_ok = False
            warnings.append(
                f"Ledger rules file permissions are {mode_octal}; recommend chmod 600 {path}"
            )
    except OSError as exc:
        warnings.append(f"Unable to stat ledger rules file: {exc}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            warnings.append("ledger_rules.json root must be a JSON object; ignoring file.")
            return LedgerRules(
                path=path, exists=True, mode_ok=mode_ok, mode_octal=mode_octal, warnings=tuple(warnings)
            )
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append(f"Failed to parse {path}: {exc}")
        return LedgerRules(
            path=path, exists=True, mode_ok=mode_ok, mode_octal=mode_octal, warnings=tuple(warnings)
        )

    def _str_tuple(key: str) -> tuple[str, ...]:
        val = raw.get(key)
        if not isinstance(val, list):
            return ()
        return tuple(str(x).strip() for x in val if str(x).strip())

    overrides_raw = raw.get("merchant_category_overrides")
    overrides: dict[str, Any] = {}
    if isinstance(overrides_raw, dict):
        for k, v in overrides_raw.items():
            ks = str(k).strip()
            if not ks:
                continue
            if isinstance(v, str) and v.strip():
                overrides[ks] = v.strip()
            elif isinstance(v, dict):
                overrides[ks] = v

    inc_raw = raw.get("income_keywords")
    income_kw: dict[str, tuple[str, ...]] = {}
    if isinstance(inc_raw, dict):
        for cat, kws in inc_raw.items():
            if isinstance(kws, list):
                cleaned = tuple(str(x).strip() for x in kws if str(x).strip())
                if cleaned:
                    income_kw[str(cat).strip()] = cleaned

    inc_sms_raw = raw.get("include_sms")
    include_sms = inc_sms_raw if isinstance(inc_sms_raw, bool) else None
    sms_db_raw = raw.get("sms_db_path")
    sms_db_path = Path(str(sms_db_raw)).expanduser() if isinstance(sms_db_raw, str) and sms_db_raw.strip() else None

    return LedgerRules(
        path=path,
        exists=True,
        mode_ok=mode_ok,
        mode_octal=mode_octal,
        include_sms=include_sms,
        sms_db_path=sms_db_path,
        self_names=_str_tuple("self_names"),
        self_cards=_str_tuple("self_cards"),
        transfer_keywords=_str_tuple("transfer_keywords"),
        merchant_category_overrides=overrides,
        income_keywords=income_kw,
        ignore_keywords=_str_tuple("ignore_keywords"),
        warnings=tuple(warnings),
    )


def init_ledger_rules(rules_path: Path | None = None, overwrite: bool = False) -> Path:
    """Create a starter 0600 ledger_rules.json template with safe placeholder examples."""
    target = (rules_path or discover_ledger_rules_path()).expanduser()
    if target.exists() and not overwrite:
        raise FileExistsError(f"Ledger rules file already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    template = {
        "include_sms": True,
        "self_names": [],
        "self_cards": [],
        "transfer_keywords": [],
        "merchant_category_overrides": {},
        "income_keywords": {},
        "ignore_keywords": [],
    }
    payload = json.dumps(template, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(target, 0o600)
    return target


def resolve_ledger_time_range(
    since: str | None = None,
    until: str | None = None,
    now: dt.datetime | None = None,
) -> tuple[int | None, int | None, str]:
    """Resolve flexible ledger period arguments into ``(since_ts, until_ts, label)``.

    Supports ``this-month``, ``last-month``, ``this-year``, ``last-year``,
    ``YYYY-MM`` (auto-fills month end if ``until`` omitted), ``YYYY``,
    relative bounds (``30d``/``7d``/``today``/``yesterday``), and ISO dates.
    """
    ref = now or dt.datetime.now()
    s_raw = (since or "").strip()
    u_raw = (until or "").strip()

    since_ts: int | None = None
    until_ts: int | None = None
    auto_until_ts: int | None = None

    if s_raw:
        sl = s_raw.lower()
        if sl == "this-month":
            start = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            since_ts = int(start.timestamp())
            last_day = calendar.monthrange(ref.year, ref.month)[1]
            auto_until_ts = int(ref.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0).timestamp())
        elif sl == "last-month":
            first_this = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            last_prev = first_this - dt.timedelta(days=1)
            start = last_prev.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = last_prev.replace(hour=23, minute=59, second=59, microsecond=0)
            since_ts = int(start.timestamp())
            auto_until_ts = int(end.timestamp())
        elif sl == "this-year":
            start = dt.datetime(ref.year, 1, 1, 0, 0, 0)
            end = dt.datetime(ref.year, 12, 31, 23, 59, 59)
            since_ts = int(start.timestamp())
            auto_until_ts = int(end.timestamp())
        elif sl == "last-year":
            y = ref.year - 1
            since_ts = int(dt.datetime(y, 1, 1, 0, 0, 0).timestamp())
            auto_until_ts = int(dt.datetime(y, 12, 31, 23, 59, 59).timestamp())
        elif re.fullmatch(r"\d{4}-\d{2}", s_raw):
            y_s, m_s = s_raw.split("-")
            year, month = int(y_s), int(m_s)
            if not (1 <= month <= 12):
                raise QueryError(f"Invalid month in --since: {s_raw!r}")
            last_day = calendar.monthrange(year, month)[1]
            since_ts = int(dt.datetime(year, month, 1, 0, 0, 0).timestamp())
            auto_until_ts = int(dt.datetime(year, month, last_day, 23, 59, 59).timestamp())
        elif re.fullmatch(r"\d{4}", s_raw):
            year = int(s_raw)
            since_ts = int(dt.datetime(year, 1, 1, 0, 0, 0).timestamp())
            auto_until_ts = int(dt.datetime(year, 12, 31, 23, 59, 59).timestamp())
        else:
            since_ts = parse_time_bound(s_raw, is_end=False)

    if u_raw:
        ul = u_raw.lower()
        if re.fullmatch(r"\d{4}-\d{2}", u_raw):
            y_s, m_s = u_raw.split("-")
            year, month = int(y_s), int(m_s)
            if not (1 <= month <= 12):
                raise QueryError(f"Invalid month in --until: {u_raw!r}")
            last_day = calendar.monthrange(year, month)[1]
            until_ts = int(dt.datetime(year, month, last_day, 23, 59, 59).timestamp())
        elif re.fullmatch(r"\d{4}", u_raw):
            year = int(u_raw)
            until_ts = int(dt.datetime(year, 12, 31, 23, 59, 59).timestamp())
        elif ul == "this-month":
            last_day = calendar.monthrange(ref.year, ref.month)[1]
            until_ts = int(ref.replace(day=last_day, hour=23, minute=59, second=59, microsecond=0).timestamp())
        elif ul == "last-month":
            first_this = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            last_prev = first_this - dt.timedelta(days=1)
            until_ts = int(last_prev.replace(hour=23, minute=59, second=59, microsecond=0).timestamp())
        else:
            until_ts = parse_time_bound(u_raw, is_end=True)
    elif auto_until_ts is not None:
        until_ts = auto_until_ts

    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise QueryError(f"--since ({s_raw}) is later than --until ({u_raw})")

    if s_raw and u_raw:
        label = f"{s_raw} .. {u_raw}"
    elif s_raw:
        label = s_raw
    elif u_raw:
        label = f".. {u_raw}"
    else:
        label = "all"
    return since_ts, until_ts, label


def _extract_bank_name(text: str) -> str:
    for pattern, canonical in _BANK_BRANDS:
        if pattern in text:
            return canonical
    return ""


def _extract_card_last4(text: str) -> str:
    if not text:
        return ""
    m = _CARD_LAST4_RE.search(text)
    if m:
        return m.group(1)
    m2 = _STAR_LAST4_RE.search(text)
    if m2:
        return m2.group(1)
    return ""


def _parse_signed_amount(text: str) -> tuple[float | None, str, str]:
    """Extract (abs_amount, currency, sign) where sign is '+', '-', or ''."""
    if not text:
        return None, "CNY", ""
    m = _SIGNED_AMOUNT_RE.search(text)
    if not m:
        amt, cur = extract_amount(text)
        return amt, cur, ""
    sign = m.group("sign") or ""
    raw_cur = (m.group("cur") or "").strip()
    cur_map = {
        "￥": "CNY",
        "¥": "CNY",
        "RMB": "CNY",
        "CNY": "CNY",
        "人民币": "CNY",
        "$": "USD",
        "USD": "USD",
        "HK$": "HKD",
        "HKD": "HKD",
        "€": "EUR",
        "EUR": "EUR",
        "£": "GBP",
        "GBP": "GBP",
        "JPY": "JPY",
    }
    currency = cur_map.get(raw_cur, "CNY")
    try:
        val = abs(float(m.group("num").replace(",", "")))
        return val, currency, sign
    except ValueError:
        return None, currency, sign


def _parse_alert_timestamp(text: str, fallback_ts: int) -> int:
    """Parse transaction datetime string from bank alert fields, falling back to message create_time."""
    if not text:
        return fallback_ts
    ref_year = dt.datetime.fromtimestamp(fallback_ts).year if fallback_ts > 0 else dt.datetime.now().year
    for rx, kind in _DT_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        try:
            if kind == "ymd_hms":
                y, mo, d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
                sec = int(m.group(6)) if m.group(6) else 0
                return int(dt.datetime(y, mo, d, h, mi, sec).timestamp())
            if kind == "md_hms":
                mo, d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                sec = int(m.group(5)) if m.group(5) else 0
                return int(dt.datetime(ref_year, mo, d, h, mi, sec).timestamp())
        except ValueError:
            continue
    return fallback_ts


def _detect_pay_channel(payment_method: str, title: str, fields: dict[str, str]) -> tuple[str, str, str]:
    """Return (channel, bank_name, card_last4) from WeChat Pay fields."""
    combined = f"{payment_method} {fields.get('支付方式', '')} {fields.get('付款方式', '')} {fields.get('退款方式', '')}"
    bank = _extract_bank_name(combined)
    last4 = _extract_card_last4(combined)
    if bank or last4 or "储蓄卡" in combined or "信用卡" in combined or "支付卡" in combined:
        return "wechat_bank_card", bank, last4
    if "零钱" in combined or "零钱" in title:
        return "wechat_balance", "", ""
    if "收款" in title:
        return "wechat_balance", "", ""
    return "wechat_balance", "", ""


def _detect_bank_channel(text: str) -> str:
    lower = text.lower()
    if "支付宝" in text or "alipay" in lower or "花呗" in text:
        return "alipay"
    if "apple pay" in lower or "applepay" in lower or "苹果支付" in text:
        return "apple_pay"
    if "财付通" in text or "微信支付" in text or "wechat" in lower:
        return "wechat_bank_card"
    return "bank_card"


def is_bank_service_account(account_name: str, username: str = "") -> bool:
    """Return True if a service account represents a bank or credit card official alert account."""
    if not account_name or username == WECHAT_PAY_USERNAME:
        return False
    if any(excl in account_name for excl in _NON_BANK_ACCOUNT_EXCLUDE):
        return False
    if _extract_bank_name(account_name):
        return True
    return "银行" in account_name or "信用卡" in account_name


def parse_bank_biz_alert(
    biz_record: dict[str, Any],
) -> dict[str, Any] | None:
    """Parse a bank official-account template card into a normalized raw ledger entry."""
    if biz_record.get("kind") != "template":
        return None

    acct_name = str(biz_record.get("account_name") or "")
    acct_user = str(biz_record.get("account") or "")
    if not is_bank_service_account(acct_name, acct_user):
        return None

    title = str(biz_record.get("title") or "")
    fields: dict[str, str] = biz_record.get("fields") or {}
    first_data = str(biz_record.get("first_data") or "")
    topline_key = str(biz_record.get("topline_key") or "")
    topline_val = str(biz_record.get("topline_value") or "")

    # Must look like a transaction / balance movement alert (reject service ratings, marketing, etc.)
    title_or_keys = f"{title} {' '.join(fields.keys())} {topline_key}"
    has_alert_signal = any(h in title_or_keys for h in _BANK_ALERT_TITLE_HINTS) or any(
        h in fields for h in _BANK_ALERT_FIELD_HINTS
    )
    if not has_alert_signal:
        return None
    if any(skip in title for skip in ("评价", "密码", "验证码", "登录", "预约", "活动", "月账单已出")):
        return None

    # Amount extraction
    amount: float | None = None
    currency = "CNY"
    sign = ""
    amount_field_text = ""
    for amt_key in (
        "交易金额",
        "消费金额",
        "支出金额",
        "扣款金额",
        "入账金额",
        "转账金额",
        "还款金额",
        "退款金额",
        "发生额",
        "金额",
    ):
        for fk, fv in fields.items():
            if amt_key in fk and fv:
                amt, cur, sg = _parse_signed_amount(fv)
                if amt is not None and amt > 0:
                    amount, currency, sign = amt, cur, sg
                    amount_field_text = f"{fk} {fv}"
                    break
        if amount is not None:
            break

    if amount is None and topline_val:
        amt, cur, sg = _parse_signed_amount(topline_val)
        if amt is not None and amt > 0:
            amount, currency, sign = amt, cur, sg
            amount_field_text = f"{topline_key} {topline_val}"

    if amount is None or amount <= 0:
        return None

    # Balance extraction
    balance_after: float | None = None
    for bal_key in ("账户余额", "可用余额", "当前余额", "卡内余额", "人民币余额", "余额"):
        for fk, fv in fields.items():
            if bal_key in fk and fv:
                b_amt, _, _ = _parse_signed_amount(fv)
                if b_amt is not None:
                    balance_after = round(b_amt, 2)
                    break
        if balance_after is not None:
            break

    # Card last4 & bank name
    card_blob = " ".join(
        [
            acct_name,
            first_data,
            topline_key,
            fields.get("交易卡号", ""),
            fields.get("卡号", ""),
            fields.get("账户", ""),
            fields.get("银行卡", ""),
            fields.get("交易账户", ""),
            fields.get("卡尾号", ""),
        ]
    )
    bank_name = _extract_bank_name(card_blob) or acct_name
    card_last4 = _extract_card_last4(card_blob)

    # Transaction type / summary / counterparty
    tx_type = (
        fields.get("交易类型")
        or fields.get("业务类型")
        or fields.get("变动类型")
        or fields.get("交易方式")
        or ""
    )
    merchant = (
        fields.get("商户名称")
        or fields.get("交易商户")
        or fields.get("消费商户")
        or fields.get("对方户名")
        or fields.get("交易对方")
        or fields.get("交易场所")
        or ""
    )
    summary_text = (
        fields.get("交易摘要")
        or fields.get("交易说明")
        or fields.get("摘要")
        or fields.get("备注")
        or tx_type
        or first_data
        or title
    )
    if not merchant:
        merchant = summary_text or bank_name

    # Timestamp
    msg_ts = int(biz_record.get("create_time") or 0)
    time_str_raw = (
        fields.get("交易时间")
        or fields.get("记账时间")
        or fields.get("发生时间")
        or fields.get("时间")
        or ""
    )
    tx_ts = _parse_alert_timestamp(time_str_raw, fallback_ts=msg_ts)

    # Direction detection
    dir_blob = f"{title} {tx_type} {summary_text} {amount_field_text} {first_data}"
    if any(w in dir_blob for w in ("退款", "退货", "冲正", "退回")):
        raw_flow = "refund"
    elif sign == "+" or any(
        w in dir_blob
        for w in ("收入", "入账", "转入", "存入", "工资", "代发", "结息", "到账", "收款", "分红", "报销")
    ):
        # Guard against phrases like "支出/转出" also appearing in header boilerplate
        if any(w in f"{tx_type} {amount_field_text}" for w in ("支出", "消费", "扣款", "转出", "取现")):
            raw_flow = "expense"
        else:
            raw_flow = "income"
    else:
        raw_flow = "expense"

    channel = _detect_bank_channel(f"{tx_type} {merchant} {summary_text}")

    return {
        "source": "bank_biz",
        "source_id": f"biz:{acct_user}:{biz_record.get('server_id') or biz_record.get('local_id')}",
        "timestamp": tx_ts,
        "msg_timestamp": msg_ts,
        "raw_flow": raw_flow,
        "amount": round(amount, 2),
        "amount_cents": round(amount * 100),
        "currency": currency,
        "merchant": merchant.strip(),
        "description": summary_text.strip(),
        "title": title,
        "channel": channel,
        "bank_name": bank_name,
        "card_last4": card_last4,
        "balance_after": balance_after,
        "raw_fields": fields,
        "account": acct_user,
        "account_name": acct_name,
    }


def normalize_pay_record(pay_record: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a parsed WeChat Pay record into a normalized raw ledger entry (or None if non-tx)."""
    title = str(pay_record.get("title") or "")
    if any(pat in title for pat in _PAY_NON_TX_TITLE_PATTERNS):
        return None
    if pay_record.get("direction") == "summary":
        return None

    amount = pay_record.get("amount")
    if amount is None or amount <= 0:
        return None

    fields: dict[str, str] = pay_record.get("fields") or {}
    direction = str(pay_record.get("direction") or "")
    merchant = str(pay_record.get("merchant") or "")
    trade_desc = str(pay_record.get("trade_desc") or "")
    payment_method = str(pay_record.get("payment_method") or "")

    # Refine special WeChat Pay voucher types discovered in real databases
    if title == "亲属卡扣款凭证":
        direction = "expense"
        user_val = fields.get("交易用户", "")
        scene_val = fields.get("支付场景", "")
        if not merchant:
            merchant = f"亲属卡({user_val})" if user_val else "亲属卡消费"
        if scene_val and not trade_desc:
            trade_desc = scene_val
    elif title in ("续费凭证", "扣费凭证", "就医支付凭证", "自定义模板", "微信支付消息"):
        if direction not in ("refund", "income"):
            direction = "expense"
        if not trade_desc:
            trade_desc = fields.get("扣费内容") or fields.get("扣费商品") or fields.get("扣费服务") or ""
        if not merchant:
            merchant = fields.get("扣费服务") or fields.get("扣费商品") or title
    elif title == "使用通知":
        # Only count as real transaction if a payment scenario & amount are present
        if not fields.get("支付场景"):
            return None
        direction = "expense"
        if not trade_desc:
            trade_desc = fields.get("支付场景", "")
    elif title in ("红包退款到账通知", "转账退款到账通知", "退款到账通知"):
        direction = "refund"
    elif title == "收款到账通知":
        direction = "income"
        if not merchant:
            merchant = fields.get("备注") or "微信收款"
    elif direction == "notice":
        # Unrecognized notice without explicit payment/refund/income semantics
        if not any(w in title for w in ("支付", "扣款", "扣费", "续费", "消费", "退款", "收款", "提现", "充值", "还款")):
            return None
        direction = "expense"

    channel, bank_name, card_last4 = _detect_pay_channel(payment_method, title, fields)

    return {
        "source": "wechat_pay",
        "source_id": f"pay:{pay_record.get('server_id') or pay_record.get('local_id')}",
        "timestamp": int(pay_record.get("create_time") or 0),
        "msg_timestamp": int(pay_record.get("create_time") or 0),
        "raw_flow": direction,
        "amount": round(float(amount), 2),
        "amount_cents": round(float(amount) * 100),
        "currency": str(pay_record.get("currency") or "CNY"),
        "merchant": merchant.strip() or title,
        "description": trade_desc.strip(),
        "title": title,
        "channel": channel,
        "bank_name": bank_name,
        "card_last4": card_last4,
        "balance_after": None,
        "raw_fields": fields,
        "account": WECHAT_PAY_USERNAME,
        "account_name": "微信支付",
    }


def classify_ledger_entry(
    entry: dict[str, Any],
    rules: LedgerRules,
) -> tuple[str, str, str] | None:
    """Classify a raw/merged ledger entry into ``(flow_type, category, reason)`` or None if ignored."""
    merchant = str(entry.get("merchant") or "")
    desc = str(entry.get("description") or "")
    title = str(entry.get("title") or "")
    fields_str = " ".join(f"{k} {v}" for k, v in (entry.get("raw_fields") or {}).items())
    haystack = f"{title} {merchant} {desc} {fields_str}"
    hay_lower = haystack.lower()

    # 1. User ignore_keywords (highest priority)
    for kw in rules.ignore_keywords:
        if kw.lower() in hay_lower:
            return None

    # 2. User merchant_category_overrides (can optionally override flow_type too)
    for pattern, target in rules.merchant_category_overrides.items():
        if pattern.lower() in hay_lower:
            if isinstance(target, dict):
                ov_flow = str(target.get("flow_type") or entry["raw_flow"])
                ov_cat = str(target.get("category") or "其他支出")
                return ov_flow, ov_cat, f"rule:override:{pattern}"
            return str(entry["raw_flow"]), str(target), f"rule:merchant_override:{pattern}"

    # 3. Internal transfer detection (strictly excluded from income & expense!)
    for kw in rules.transfer_keywords:
        if kw.lower() in hay_lower:
            return "transfer", "本人账户互转", f"rule:transfer_keyword:{kw}"

    # Self-name matching: when a transfer/bank alert involves user's own name
    for sname in rules.self_names:
        if sname and sname.lower() in f"{merchant} {desc} {fields_str}".lower():
            return "transfer", "本人账户互转", f"rule:self_name:{sname}"

    # Self-card cross-account transfer (e.g. bank alert mentioning another own card last4 in counterparty/desc)
    own_card = str(entry.get("card_last4") or "")
    for scard in rules.self_cards:
        if scard and scard != own_card and scard in f"{merchant} {desc}":
            return "transfer", "本人账户互转", f"rule:self_card:{scard}"

    # Built-in internal transfer patterns
    for t_cat, keywords in _TRANSFER_BUILTIN_RULES:
        for kw in keywords:
            if kw.lower() in hay_lower:
                return "transfer", t_cat, f"builtin:transfer:{kw}"

    raw_flow = str(entry.get("raw_flow") or "expense")

    # 4. Refund
    if raw_flow == "refund":
        return "refund", "消费退款", "builtin:refund"

    # 5. Income
    if raw_flow == "income":
        for cat, kws in rules.income_keywords.items():
            for kw in kws:
                if kw.lower() in hay_lower:
                    return "income", cat, f"rule:income_keyword:{kw}"
        for cat, kws in _INCOME_CATEGORY_RULES:
            for kw in kws:
                if kw.lower() in hay_lower:
                    return "income", cat, f"builtin:income:{kw}"
        return "income", "其他收入", "fallback:income"

    # 6. Expense — check specific merchant/title keywords first (strip bank boilerplate "Apple Pay" / "招行一卡通")
    exp_hay = re.sub(r"apple\s*pay|招商银行一卡通|招行一卡通|一卡通", " ", hay_lower, flags=re.IGNORECASE)
    for cat, kws in _EXPENSE_CATEGORY_RULES:
        for kw in kws:
            if kw.lower() in exp_hay:
                return "expense", cat, f"builtin:expense:{kw}"

    # 7. Unclassified bank/SMS quick-pay / Alipay / Apple Pay alerts (without granular merchant)
    channel = str(entry.get("channel") or "")
    if entry.get("source") in ("bank_biz", "mac_sms") and (
        channel in ("alipay", "apple_pay")
        or any(w in haystack for w in ("支付宝", "快捷支付", "网联", "财付通", "银联消费", "POS消费"))
    ):
        return "expense", "支付宝快捷/未细分银行扣款", f"builtin:bank_channel:{channel}"

    return "expense", "其他支出", "fallback:expense"


def _flows_compatible_for_dedup(flow_a: str, flow_b: str) -> bool:
    if flow_a == flow_b:
        return True
    # A WeChat Pay refund often arrives as an "income" (credit) alert on the bank card/SMS
    if {flow_a, flow_b} == {"refund", "income"}:
        return True
    # A self-transfer (e.g. WeChat balance withdrawal/top-up) may appear as income/expense on bank side
    return "transfer" in (flow_a, flow_b)


def _can_merge_pay_and_bank(
    pay_item: dict[str, Any],
    bank_item: dict[str, Any],
    window_sec: int = DEDUP_WINDOW_SECONDS,
) -> int | None:
    """Return time delta in seconds if a WeChat Pay and Bank alert (biz/sms) represent the same tx."""
    if pay_item["amount_cents"] != bank_item["amount_cents"]:
        return None
    if pay_item["currency"] != bank_item["currency"]:
        return None
    if not _flows_compatible_for_dedup(pay_item["flow_type"], bank_item["flow_type"]):
        return None

    deltas = [
        abs(pay_item["timestamp"] - bank_item["timestamp"]),
        abs(pay_item["timestamp"] - bank_item["msg_timestamp"]),
    ]
    best_delta = min(deltas)
    if best_delta > window_sec:
        return None

    # Card last4 consistency check
    p_card = pay_item.get("card_last4") or ""
    b_card = bank_item.get("card_last4") or ""
    if p_card and b_card and p_card != b_card:
        return None

    # Guard against merging an unrelated Alipay / Apple Pay charge with a WeChat Pay transaction
    if bank_item["channel"] in ("alipay", "apple_pay") and pay_item["flow_type"] == "expense":
        return None
    # Pure WeChat balance spending does not hit a bank card
    if pay_item["channel"] == "wechat_balance" and pay_item["flow_type"] == "expense":
        return None

    return best_delta


def _can_merge_bank_biz_and_sms(
    biz_item: dict[str, Any],
    sms_item: dict[str, Any],
    window_sec: int = DEDUP_WINDOW_SECONDS,
) -> int | None:
    """Return time delta if a bank_biz alert and mac_sms alert describe the exact same bank event."""
    if biz_item["amount_cents"] != sms_item["amount_cents"]:
        return None
    if biz_item["currency"] != sms_item["currency"]:
        return None
    if not _flows_compatible_for_dedup(biz_item["flow_type"], sms_item["flow_type"]):
        return None

    b_card = biz_item.get("card_last4") or ""
    s_card = sms_item.get("card_last4") or ""
    if b_card and s_card and b_card != s_card:
        return None

    b_bank = biz_item.get("bank_name") or ""
    s_bank = sms_item.get("bank_name") or ""
    if b_bank and s_bank and b_bank != s_bank:
        return None

    deltas = [
        abs(biz_item["timestamp"] - sms_item["timestamp"]),
        abs(biz_item["msg_timestamp"] - sms_item["msg_timestamp"]),
    ]
    best_delta = min(deltas)
    return best_delta if best_delta <= window_sec else None


def deduplicate_and_merge(
    pay_entries: list[dict[str, Any]],
    biz_entries: list[dict[str, Any]],
    sms_entries: list[dict[str, Any]] | None = None,
    window_sec: int = DEDUP_WINDOW_SECONDS,
) -> tuple[list[dict[str, Any]], int]:
    """Three-source cross-source deduplication across wechat_pay, bank_biz, and mac_sms.

    Priority order:
      1. Keep WeChat Pay's exact merchant/category while enriching with bank card last4 and balance.
      2. Deduplicate identical bank events appearing in both bank_biz and mac_sms.
      3. Never merge different bank cards (protected by card_last4/bank_name equality).
    """
    sms_list = list(sms_entries or [])
    used_biz: set[int] = set()
    used_sms: set[int] = set()
    merged_list: list[dict[str, Any]] = []
    merged_count = 0

    def _enrich_from_bank(target: dict[str, Any], bank_rec: dict[str, Any], delta: int) -> None:
        if bank_rec["source"] not in target["merged_sources"]:
            target["merged_sources"].append(bank_rec["source"])
        target["source_ids"].append(bank_rec["source_id"])
        if not target.get("bank_name") and bank_rec.get("bank_name"):
            target["bank_name"] = bank_rec["bank_name"]
        if not target.get("card_last4") and bank_rec.get("card_last4"):
            target["card_last4"] = bank_rec["card_last4"]
        if bank_rec.get("balance_after") is not None and target.get("balance_after") is None:
            target["balance_after"] = bank_rec["balance_after"]
        if bank_rec["flow_type"] == "transfer" and target["flow_type"] != "transfer":
            target["flow_type"] = "transfer"
            target["category"] = bank_rec["category"]
            target["classification_reason"] = bank_rec["classification_reason"]
        prev_d = target.get("dedup_delta_seconds")
        if prev_d is None or delta < prev_d:
            target["dedup_delta_seconds"] = delta

    # Step 1: Match each WeChat Pay entry against bank_biz and/or mac_sms
    for p in pay_entries:
        combined = dict(p)
        combined["merged_sources"] = ["wechat_pay"]
        combined["source_ids"] = [p["source_id"]]

        # Match best bank_biz
        best_biz_idx: int | None = None
        best_biz_delta: int | None = None
        for idx, b in enumerate(biz_entries):
            if idx in used_biz:
                continue
            delta = _can_merge_pay_and_bank(p, b, window_sec=window_sec)
            if delta is not None and (best_biz_delta is None or delta < best_biz_delta):
                best_biz_delta = delta
                best_biz_idx = idx

        if best_biz_idx is not None and best_biz_delta is not None:
            used_biz.add(best_biz_idx)
            merged_count += 1
            _enrich_from_bank(combined, biz_entries[best_biz_idx], best_biz_delta)

        # Match best mac_sms
        best_sms_idx: int | None = None
        best_sms_delta: int | None = None
        for idx, s in enumerate(sms_list):
            if idx in used_sms:
                continue
            delta = _can_merge_pay_and_bank(p, s, window_sec=window_sec)
            if delta is not None and (best_sms_delta is None or delta < best_sms_delta):
                best_sms_delta = delta
                best_sms_idx = idx

        if best_sms_idx is not None and best_sms_delta is not None:
            used_sms.add(best_sms_idx)
            merged_count += 1
            _enrich_from_bank(combined, sms_list[best_sms_idx], best_sms_delta)

        merged_list.append(combined)

    # Step 2: Deduplicate remaining bank_biz entries against remaining mac_sms entries
    for idx, b in enumerate(biz_entries):
        if idx in used_biz:
            continue
        combined = dict(b)
        combined["merged_sources"] = ["bank_biz"]
        combined["source_ids"] = [b["source_id"]]

        best_sms_idx = None
        best_sms_delta = None
        for s_idx, s in enumerate(sms_list):
            if s_idx in used_sms:
                continue
            delta = _can_merge_bank_biz_and_sms(b, s, window_sec=window_sec)
            if delta is not None and (best_sms_delta is None or delta < best_sms_delta):
                best_sms_delta = delta
                best_sms_idx = s_idx

        if best_sms_idx is not None and best_sms_delta is not None:
            used_sms.add(best_sms_idx)
            merged_count += 1
            _enrich_from_bank(combined, sms_list[best_sms_idx], best_sms_delta)

        merged_list.append(combined)

    # Step 3: Remaining standalone mac_sms entries
    for s_idx, s in enumerate(sms_list):
        if s_idx in used_sms:
            continue
        single = dict(s)
        single["merged_sources"] = ["mac_sms"]
        single["source_ids"] = [s["source_id"]]
        merged_list.append(single)

    merged_list.sort(key=lambda item: (item["timestamp"], item["source_id"]), reverse=True)
    return merged_list, merged_count


def _account_identity(entry: dict[str, Any]) -> str:
    """Return distinct account identity (e.g. '招商银行:1122', '工商银行:3344', 'wechat_balance')."""
    bank = str(entry.get("bank_name") or "")
    last4 = str(entry.get("card_last4") or "")
    if bank or last4:
        return f"{bank}:{last4}"
    return str(entry.get("channel") or entry.get("source") or "")


def _looks_like_external_consumption(entry: dict[str, Any]) -> bool:
    """Return True if an expense is clearly a regular merchant purchase (not a card transfer)."""
    if entry.get("source") == "wechat_pay":
        title = str(entry.get("title") or "")
        # WeChat Pay vouchers to named external merchants are consumption, not bank-to-bank self-transfers
        if title in ("微信支付凭证", "扣费凭证", "续费凭证", "就医支付凭证", "亲属卡扣款凭证"):
            return True
    return entry.get("channel") in ("alipay", "apple_pay")


def _looks_like_transfer_or_bank_move(entry: dict[str, Any]) -> bool:
    """Return True if a bank/SMS entry could be a cross-card self-transfer or credit card repayment."""
    if entry.get("source") not in ("bank_biz", "mac_sms"):
        return False
    if _looks_like_external_consumption(entry):
        return False
    blob = f"{entry.get('title', '')} {entry.get('merchant', '')} {entry.get('description', '')}"
    if (
        any(w in blob for w in ("工资", "代发", "结息", "分红", "退款", "退货", "消费", "快捷支付", "POS", "银联消费", "刷卡"))
        and "还款" not in blob
    ):
        return False
    return any(w in blob for w in ("转账", "转出", "转入", "汇出", "汇入", "网银", "跨行", "行内", "还款", "入账", "支出", "支取", "存入", "动账"))


def pair_cross_card_self_transfers(
    entries: list[dict[str, Any]],
    window_sec: int = SELF_TRANSFER_PAIR_WINDOW_SECONDS,
) -> list[dict[str, Any]]:
    """Pair same-amount opposite-direction movements across two different own cards/accounts.

    Catches Card A transfer-out X + Card B transfer-in X within ±30 min (or debit card
    repayment out + credit card repayment in), reclassifying BOTH legs as ``transfer``
    so self-in/self-out never pollutes real income or expense.
    """
    paired_indices: set[int] = set()
    transfer_pairs: list[dict[str, Any]] = []

    out_candidates = [
        idx
        for idx, e in enumerate(entries)
        if e["flow_type"] in ("expense", "transfer") and _looks_like_transfer_or_bank_move(e)
    ]
    in_candidates = [
        idx
        for idx, e in enumerate(entries)
        if e["flow_type"] in ("income", "transfer") and _looks_like_transfer_or_bank_move(e)
    ]

    for o_idx in out_candidates:
        if o_idx in paired_indices:
            continue
        out_e = entries[o_idx]
        out_acct = _account_identity(out_e)

        best_i_idx: int | None = None
        best_delta: int | None = None
        for i_idx in in_candidates:
            if i_idx == o_idx or i_idx in paired_indices:
                continue
            in_e = entries[i_idx]
            if out_e["amount_cents"] != in_e["amount_cents"]:
                continue
            if out_e["currency"] != in_e["currency"]:
                continue
            # Must be two DISTINCT accounts/cards (e.g., CMB *1122 -> ICBC *3344, or CMB *1122 -> CMB *5566)
            in_acct = _account_identity(in_e)
            if not out_acct or not in_acct or out_acct == in_acct:
                continue
            delta = abs(out_e["timestamp"] - in_e["timestamp"])
            if delta > window_sec:
                continue
            # At least one side must be unclassified income/expense or already transfer
            if out_e["flow_type"] == "transfer" and in_e["flow_type"] == "transfer":
                # Still link them as a pair for audit visibility
                pass
            if best_delta is None or delta < best_delta:
                best_delta = delta
                best_i_idx = i_idx

        if best_i_idx is not None and best_delta is not None:
            in_e = entries[best_i_idx]
            paired_indices.add(o_idx)
            paired_indices.add(best_i_idx)

            is_cc = "信用卡" in f"{out_e.get('bank_name', '')} {in_e.get('bank_name', '')} {out_e.get('description', '')} {in_e.get('description', '')}"
            t_cat = "信用卡还款" if is_cc else "本人账户互转"
            reason = "auto_pair:credit_card_repayment" if is_cc else "auto_pair:cross_card_self_transfer"
            pair_id = f"tp:{out_e['source_id']}->{in_e['source_id']}"

            for leg, role in ((out_e, "out"), (in_e, "in")):
                leg["flow_type"] = "transfer"
                leg["category"] = t_cat
                leg["classification_reason"] = reason
                leg["transfer_pair_id"] = pair_id
                leg["transfer_leg"] = role

            transfer_pairs.append(
                {
                    "pair_id": pair_id,
                    "category": t_cat,
                    "amount": out_e["amount"],
                    "currency": out_e["currency"],
                    "from_account": out_acct,
                    "to_account": _account_identity(in_e),
                    "out_time": format_timestamp(out_e["timestamp"]),
                    "in_time": format_timestamp(in_e["timestamp"]),
                    "delta_seconds": best_delta,
                }
            )

    return transfer_pairs


def _normalize_merchant_key(name: str) -> str:
    cleaned = re.sub(r"[\s()（）\-_·•,，.。/]+", "", (name or "").lower())
    return cleaned


def _merchants_similar(m1: str, m2: str) -> bool:
    k1 = _normalize_merchant_key(m1)
    k2 = _normalize_merchant_key(m2)
    if not k1 or not k2:
        return False
    if k1 == k2:
        return True
    return len(k1) >= 2 and len(k2) >= 2 and (k1 in k2 or k2 in k1)


def pair_refunds_to_expenses(
    entries: list[dict[str, Any]],
    lookback_sec: int = REFUND_LOOKBACK_SECONDS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair refunds with their original expenses within a 30-day lookback window.

    Mutates each expense entry in place with:
      - ``refunded_amount`` / ``refunded_cents``
      - ``effective_amount`` / ``effective_cents`` (= original - refunded)
      - ``refund_status``: ``"none"``, ``"partial_refund"``, or ``"full_refund"``
      - ``paired_refund_ids``

    Mutates each refund entry in place with ``paired_expense_id`` (or ``None`` if unmatched).
    Returns ``(refunded_pairs, unmatched_refunds)``.
    """
    for e in entries:
        if e["flow_type"] == "expense":
            e["refunded_cents"] = 0
            e["refunded_amount"] = 0.0
            e["effective_cents"] = e["amount_cents"]
            e["effective_amount"] = e["amount"]
            e["refund_status"] = "none"
            e["paired_refund_ids"] = []
        elif e["flow_type"] == "refund":
            e["paired_expense_id"] = None

    # Process refunds oldest-first so multi-part refunds match deterministically
    refund_indices = sorted(
        (idx for idx, e in enumerate(entries) if e["flow_type"] == "refund"),
        key=lambda i: (entries[i]["timestamp"], entries[i]["source_id"]),
    )

    refunded_pairs: list[dict[str, Any]] = []
    unmatched_refunds: list[dict[str, Any]] = []

    for r_idx in refund_indices:
        ref = entries[r_idx]
        ref_cents = ref["amount_cents"]
        ref_ts = ref["timestamp"]

        best_e_idx: int | None = None
        best_score: tuple[int, int, int] | None = None  # lower is better: (tier, amt_diff, time_delta)

        for e_idx, exp in enumerate(entries):
            if exp["flow_type"] != "expense":
                continue
            if exp["currency"] != ref["currency"]:
                continue
            remaining = exp["effective_cents"]
            if remaining < ref_cents:
                continue
            # Original purchase must happen before (or within 60s clock skew of) refund, and within 30 days
            delta = ref_ts - exp["timestamp"]
            if delta < -60 or delta > lookback_sec:
                continue

            same_merchant = _merchants_similar(exp["merchant"], ref["merchant"])
            same_card = bool(
                exp.get("card_last4") and ref.get("card_last4") and exp["card_last4"] == ref["card_last4"]
            )
            exact_amt = remaining == ref_cents

            # Tier 0: same merchant + exact full amount
            # Tier 1: same merchant + partial refund (remaining > ref_cents)
            # Tier 2: bank/SMS refund without granular merchant, but same card/channel + exact amount within 14d
            if same_merchant and exact_amt:
                tier = 0
            elif same_merchant:
                tier = 1
            elif (
                exact_amt
                and delta <= 14 * 86400
                and (same_card or exp["channel"] == ref["channel"])
                and (ref["source"] in ("bank_biz", "mac_sms") or exp["source"] in ("bank_biz", "mac_sms"))
            ):
                tier = 2
            else:
                continue

            score = (tier, remaining - ref_cents, abs(delta))
            if best_score is None or score < best_score:
                best_score = score
                best_e_idx = e_idx

        if best_e_idx is not None:
            exp = entries[best_e_idx]
            exp["refunded_cents"] += ref_cents
            exp["refunded_amount"] = round(exp["refunded_cents"] / 100.0, 2)
            exp["effective_cents"] = max(0, exp["amount_cents"] - exp["refunded_cents"])
            exp["effective_amount"] = round(exp["effective_cents"] / 100.0, 2)
            exp["refund_status"] = "full_refund" if exp["effective_cents"] == 0 else "partial_refund"
            exp["paired_refund_ids"].append(ref["source_id"])
            ref["paired_expense_id"] = exp["source_id"]

            refunded_pairs.append(
                {
                    "expense_id": exp["source_id"],
                    "refund_id": ref["source_id"],
                    "merchant": exp["merchant"],
                    "category": exp["category"],
                    "original_amount": exp["amount"],
                    "refund_amount": ref["amount"],
                    "effective_amount": exp["effective_amount"],
                    "refund_status": exp["refund_status"],
                    "currency": exp["currency"],
                    "expense_time": format_timestamp(exp["timestamp"]),
                    "refund_time": format_timestamp(ref["timestamp"]),
                }
            )
        else:
            unmatched_refunds.append(
                {
                    "refund_id": ref["source_id"],
                    "merchant": ref["merchant"],
                    "amount": ref["amount"],
                    "currency": ref["currency"],
                    "time": format_timestamp(ref["timestamp"]),
                    "timestamp": ref["timestamp"],
                }
            )

    return refunded_pairs, unmatched_refunds


def _finalize_entry(raw: dict[str, Any]) -> dict[str, Any]:
    channel = str(raw.get("channel") or "other")
    is_expense = raw["flow_type"] == "expense"
    eff_amt = raw.get("effective_amount", raw["amount"]) if is_expense else raw["amount"]
    eff_cents = raw.get("effective_cents", raw["amount_cents"]) if is_expense else raw["amount_cents"]
    entry: dict[str, Any] = {
        "id": raw["source_ids"][0] if raw.get("source_ids") else raw["source_id"],
        "timestamp": int(raw["timestamp"]),
        "time": format_timestamp(raw["timestamp"]),
        "flow_type": raw["flow_type"],
        "category": raw["category"],
        "classification_reason": raw["classification_reason"],
        "amount": round(float(raw["amount"]), 2),
        "amount_cents": int(raw["amount_cents"]),
        "effective_amount": round(float(eff_amt), 2),
        "effective_cents": int(eff_cents),
        "refunded_amount": round(float(raw.get("refunded_amount", 0.0)), 2) if is_expense else 0.0,
        "refund_status": str(raw.get("refund_status", "none")) if is_expense else "none",
        "currency": raw["currency"],
        "merchant": raw["merchant"],
        "description": raw["description"],
        "title": raw["title"],
        "channel": channel,
        "channel_label": CHANNEL_LABELS.get(channel, channel),
        "bank_name": raw.get("bank_name") or "",
        "card_last4": raw.get("card_last4") or "",
        "balance_after": raw.get("balance_after"),
        "merged_sources": raw.get("merged_sources") or [raw["source"]],
        "source_ids": raw.get("source_ids") or [raw["source_id"]],
    }
    if raw.get("paired_refund_ids"):
        entry["paired_refund_ids"] = list(raw["paired_refund_ids"])
    if raw.get("paired_expense_id"):
        entry["paired_expense_id"] = raw["paired_expense_id"]
    if raw.get("transfer_pair_id"):
        entry["transfer_pair_id"] = raw["transfer_pair_id"]
        entry["transfer_leg"] = raw.get("transfer_leg", "")
    return entry


def collect_ledger_entries(
    store: WeChatStore,
    config: AppConfig,
    since_ts: int | None = None,
    until_ts: int | None = None,
    rules: LedgerRules | None = None,
    include_sms: bool | None = None,
    sms_db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load, classify, 3-source deduplicate, pair cross-card self-transfers, and pair refunds."""
    active_rules = rules or load_ledger_rules()

    # Expand lookback for refund pairing (30 days before since_ts) and small post-boundary buffer
    fetch_since = (
        (since_ts - REFUND_LOOKBACK_SECONDS) if since_ts is not None else None
    )
    fetch_until = (
        (until_ts + max(DEDUP_WINDOW_SECONDS, SELF_TRANSFER_PAIR_WINDOW_SECONDS))
        if until_ts is not None
        else None
    )

    pay_entries: list[dict[str, Any]] = []
    biz_entries: list[dict[str, Any]] = []
    sms_entries: list[dict[str, Any]] = []
    bank_accounts_seen: set[str] = set()
    latest_card_balances: dict[str, dict[str, Any]] = {}

    def _record_balance(norm: dict[str, Any]) -> None:
        if norm.get("balance_after") is None:
            return
        # Only track balances within or before requested until_ts
        if until_ts is not None and norm["timestamp"] > until_ts:
            return
        card_key = f"{norm['bank_name']}:{norm['card_last4'] or 'unknown'}"
        prev_snap = latest_card_balances.get(card_key)
        if prev_snap is None or norm["timestamp"] > prev_snap["timestamp"]:
            latest_card_balances[card_key] = {
                "bank_name": norm["bank_name"],
                "card_last4": norm["card_last4"],
                "balance": norm["balance_after"],
                "currency": norm["currency"],
                "timestamp": norm["timestamp"],
                "time": format_timestamp(norm["timestamp"]),
                "source": norm["source"],
            }

    # 1. Source A: WeChat Pay (gh_3dfda90e39d6)
    for shard_path, table_name in store.find_chat_shards(WECHAT_PAY_USERNAME, include_biz=True):
        with open_readonly_db(shard_path) as conn:
            where_parts: list[str] = []
            params: list[Any] = []
            if fetch_since is not None:
                where_parts.append("create_time >= ?")
                params.append(fetch_since)
            if fetch_until is not None:
                where_parts.append("create_time <= ?")
                params.append(fetch_until)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql = (
                f"SELECT local_id, server_id, create_time, message_content, compress_content, WCDB_CT_message_content "
                f"FROM {table_name} {where_sql} ORDER BY create_time DESC, local_id DESC"
            )
            for lid, sid, ct, mc, cc, ct_flag in conn.execute(sql, params):
                txt = decompress_content(mc, ct_flag) or decompress_content(cc, None)
                parsed_pay = parse_pay_record(txt, int(ct or 0), int(lid), int(sid or 0))
                if not parsed_pay:
                    continue
                norm = normalize_pay_record(parsed_pay)
                if not norm:
                    continue
                classified = classify_ledger_entry(norm, active_rules)
                if classified is None:
                    continue
                norm["flow_type"], norm["category"], norm["classification_reason"] = classified
                pay_entries.append(norm)

    # 2. Source B: Bank official service account alerts in biz_message_*.db
    md5_map = store.md5_to_username()
    for shard_path in store.inventory.biz_message_dbs:
        with open_readonly_db(shard_path) as conn:
            for table_name in store.list_msg_tables(conn):
                acct = md5_map.get(table_name[4:], f"biz_{table_name[4:12]}")
                if acct == WECHAT_PAY_USERNAME:
                    continue
                acct_name = store.display_name(acct)
                if config.privacy.is_excluded(acct, acct_name):
                    continue
                if not is_bank_service_account(acct_name, acct):
                    continue
                bank_accounts_seen.add(acct_name)

                where_parts = []
                params = []
                if fetch_since is not None:
                    where_parts.append("create_time >= ?")
                    params.append(fetch_since)
                if fetch_until is not None:
                    where_parts.append("create_time <= ?")
                    params.append(fetch_until)
                where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
                sql = (
                    f"SELECT local_id, server_id, create_time, message_content, compress_content, WCDB_CT_message_content "
                    f"FROM {table_name} {where_sql} ORDER BY create_time DESC, local_id DESC"
                )
                for lid, sid, ct, mc, cc, ct_flag in conn.execute(sql, params):
                    txt = decompress_content(mc, ct_flag) or decompress_content(cc, None)
                    if "template_detail" not in txt and "template_header" not in txt:
                        continue
                    biz_rec = parse_biz_record(txt, acct, acct_name, int(ct or 0), int(lid), int(sid or 0))
                    norm = parse_bank_biz_alert(biz_rec)
                    if not norm:
                        continue
                    classified = classify_ledger_entry(norm, active_rules)
                    if classified is None:
                        continue
                    norm["flow_type"], norm["category"], norm["classification_reason"] = classified
                    biz_entries.append(norm)
                    _record_balance(norm)

    # 3. Source C: macOS Messages bank SMS alerts (~/Library/Messages/chat.db) — auto-detect, graceful degrade
    sms_enabled = (
        include_sms
        if include_sms is not None
        else (active_rules.include_sms if active_rules.include_sms is not None else True)
    )
    resolved_sms_db = sms_db_path or active_rules.sms_db_path or DEFAULT_MAC_SMS_DB
    sms_status: dict[str, Any]
    if sms_enabled:
        raw_sms, sms_status = read_bank_sms_entries(
            sms_db_path=resolved_sms_db,
            since_ts=fetch_since,
            until_ts=fetch_until,
        )
        for norm in raw_sms:
            classified = classify_ledger_entry(norm, active_rules)
            if classified is None:
                continue
            norm["flow_type"], norm["category"], norm["classification_reason"] = classified
            sms_entries.append(norm)
            if norm.get("bank_name"):
                bank_accounts_seen.add(f"{norm['bank_name']}(SMS)")
            _record_balance(norm)
    else:
        sms_status = {"status": "disabled", "readable": False, "path": str(resolved_sms_db.expanduser())}

    # 4. Three-source deduplication (wechat_pay + bank_biz + mac_sms)
    merged_raw, dedup_count = deduplicate_and_merge(pay_entries, biz_entries, sms_entries)

    # 5. Cross-card same-amount self-transfer bidirectional pairing (±30 min)
    all_transfer_pairs = pair_cross_card_self_transfers(merged_raw)

    # 6. Refund-to-expense category-level pairing (30-day lookback)
    all_refunded_pairs, all_unmatched_refunds = pair_refunds_to_expenses(merged_raw)

    # 7. Filter entries & pair audit lists down to the exact requested [since_ts, until_ts] period
    def _in_range(ts: int) -> bool:
        if since_ts is not None and ts < since_ts:
            return False
        return not (until_ts is not None and ts > until_ts)

    final_entries: list[dict[str, Any]] = []
    in_range_ids: set[str] = set()
    for item in merged_raw:
        if not _in_range(int(item["timestamp"])):
            continue
        fin = _finalize_entry(item)
        final_entries.append(fin)
        in_range_ids.add(item["source_id"])

    period_refunded_pairs = [
        p for p in all_refunded_pairs if p["expense_id"] in in_range_ids or p["refund_id"] in in_range_ids
    ]
    period_unmatched_refunds = [
        u for u in all_unmatched_refunds if _in_range(int(u["timestamp"]))
    ]
    period_transfer_pairs = [
        tp for tp in all_transfer_pairs
        if any(e.get("transfer_pair_id") == tp["pair_id"] for e in final_entries)
    ]

    # Count in-range raw records per source for transparent reporting
    pay_in_range = sum(1 for e in pay_entries if _in_range(int(e["timestamp"])))
    biz_in_range = sum(1 for e in biz_entries if _in_range(int(e["timestamp"])))
    sms_in_range = sum(1 for e in sms_entries if _in_range(int(e["timestamp"])))

    meta = {
        "pay_raw_count": pay_in_range,
        "bank_biz_raw_count": biz_in_range,
        "mac_sms_raw_count": sms_in_range,
        "mac_sms_status": sms_status,
        "dedup_merged_count": dedup_count,
        "bank_accounts_detected": sorted(bank_accounts_seen),
        "card_balances": sorted(
            latest_card_balances.values(),
            key=lambda x: (x["bank_name"], x["card_last4"]),
        ),
        "refunded_pairs": period_refunded_pairs,
        "unmatched_refunds": period_unmatched_refunds,
        "transfer_pairs": period_transfer_pairs,
        "rules_loaded": active_rules.exists,
        "rules_warnings": list(active_rules.warnings),
    }
    return final_entries, meta


def query_ledger_summary(
    store: WeChatStore,
    config: AppConfig,
    since: str | None = None,
    until: str | None = None,
    rules_path: Path | None = None,
    include_sms: bool | None = None,
    sms_db_path: Path | None = None,
) -> dict[str, Any]:
    """Generate a structured financial summary with category-level refund netting and transfer isolation."""
    since_ts, until_ts, period_label = resolve_ledger_time_range(since, until)
    rules = load_ledger_rules(rules_path)
    entries, meta = collect_ledger_entries(
        store,
        config,
        since_ts=since_ts,
        until_ts=until_ts,
        rules=rules,
        include_sms=include_sms,
        sms_db_path=sms_db_path,
    )

    gross_expense = 0.0
    effective_expense_total = 0.0
    paired_refund_offset = 0.0
    unmatched_refund_total = 0.0
    refund_total = 0.0
    income_total = 0.0
    transfer_total = 0.0

    counts = {
        "expense": 0,
        "effective_expense": 0,
        "full_refunded_expense": 0,
        "partial_refunded_expense": 0,
        "income": 0,
        "transfer": 0,
        "refund": 0,
    }
    expense_by_cat: dict[str, dict[str, Any]] = {}
    income_by_cat: dict[str, dict[str, Any]] = {}
    transfer_by_cat: dict[str, dict[str, Any]] = {}
    expense_by_channel: dict[str, dict[str, Any]] = {}
    by_currency: dict[str, dict[str, float]] = {}

    for e in entries:
        ft = e["flow_type"]
        amt = float(e["amount"])
        cur = e["currency"]

        cur_bucket = by_currency.setdefault(
            cur, {"gross_expense": 0.0, "effective_expense": 0.0, "refund": 0.0, "income": 0.0, "transfer": 0.0}
        )
        if ft == "expense":
            counts["expense"] += 1
            eff = float(e["effective_amount"])
            ref_amt = float(e["refunded_amount"])
            r_status = e["refund_status"]
            if r_status == "full_refund":
                counts["full_refunded_expense"] += 1
            elif r_status == "partial_refund":
                counts["partial_refunded_expense"] += 1
            if eff > 0:
                counts["effective_expense"] += 1

            cur_bucket["gross_expense"] += amt
            cur_bucket["effective_expense"] += eff
            if cur == "CNY":
                gross_expense += amt
                effective_expense_total += eff
                paired_refund_offset += ref_amt
                # Fully refunded ("bought then returned") items are completely excluded from category & channel totals
                if eff > 0:
                    cb = expense_by_cat.setdefault(
                        e["category"],
                        {"category": e["category"], "amount": 0.0, "gross_amount": 0.0, "count": 0},
                    )
                    cb["amount"] += eff
                    cb["gross_amount"] += amt
                    cb["count"] += 1
                    chb = expense_by_channel.setdefault(
                        e["channel"],
                        {"channel": e["channel"], "label": e["channel_label"], "amount": 0.0, "count": 0},
                    )
                    chb["amount"] += eff
                    chb["count"] += 1
        elif ft == "refund":
            counts["refund"] += 1
            cur_bucket["refund"] += amt
            if cur == "CNY":
                refund_total += amt
                if not e.get("paired_expense_id"):
                    unmatched_refund_total += amt
        elif ft == "income":
            counts["income"] += 1
            cur_bucket["income"] += amt
            if cur == "CNY":
                income_total += amt
                ib = income_by_cat.setdefault(e["category"], {"category": e["category"], "amount": 0.0, "count": 0})
                ib["amount"] += amt
                ib["count"] += 1
        elif ft == "transfer":
            counts["transfer"] += 1
            cur_bucket["transfer"] += amt
            if cur == "CNY":
                transfer_total += amt
                tb = transfer_by_cat.setdefault(e["category"], {"category": e["category"], "amount": 0.0, "count": 0})
                tb["amount"] += amt
                tb["count"] += 1

    # Net expense = sum of post-refund effective expenses minus any cross-period unmatched refunds
    net_expense = round(effective_expense_total - unmatched_refund_total, 2)
    net_cashflow = round(income_total - net_expense, 2)

    def _finalize_breakdown(bucket_map: dict[str, dict[str, Any]], total: float) -> list[dict[str, Any]]:
        rows = sorted(bucket_map.values(), key=lambda x: (-x["amount"], x["category"]))
        out: list[dict[str, Any]] = []
        for r in rows:
            pct = round((r["amount"] / total) * 100, 1) if total > 0 else 0.0
            row_out: dict[str, Any] = {
                "category": r["category"],
                "amount": round(r["amount"], 2),
                "count": r["count"],
                "ratio_pct": pct,
            }
            if "gross_amount" in r and round(r["gross_amount"], 2) != round(r["amount"], 2):
                row_out["gross_amount"] = round(r["gross_amount"], 2)
            out.append(row_out)
        return out

    channel_rows = sorted(expense_by_channel.values(), key=lambda x: (-x["amount"], x["channel"]))
    channels_out = [
        {
            "channel": r["channel"],
            "label": r["label"],
            "amount": round(r["amount"], 2),
            "count": r["count"],
            "ratio_pct": round((r["amount"] / effective_expense_total) * 100, 1) if effective_expense_total > 0 else 0.0,
        }
        for r in channel_rows
    ]

    return {
        "period": {
            "label": period_label,
            "since": format_timestamp(since_ts) if since_ts else None,
            "until": format_timestamp(until_ts) if until_ts else None,
        },
        "currency": "CNY",
        "totals": {
            "income": round(income_total, 2),
            "gross_expense": round(gross_expense, 2),
            "paired_refund_offset": round(paired_refund_offset, 2),
            "unmatched_refund": round(unmatched_refund_total, 2),
            "refund": round(refund_total, 2),
            "net_expense": net_expense,
            "net_cashflow": net_cashflow,
            "transfer": round(transfer_total, 2),
        },
        "counts": {
            "total": len(entries),
            **counts,
        },
        "expense_by_category": _finalize_breakdown(expense_by_cat, effective_expense_total),
        "income_by_category": _finalize_breakdown(income_by_cat, income_total),
        "transfer_by_category": _finalize_breakdown(transfer_by_cat, transfer_total),
        "expense_by_channel": channels_out,
        "refunded_pairs": meta["refunded_pairs"],
        "unmatched_refunds": meta["unmatched_refunds"],
        "transfer_pairs": meta["transfer_pairs"],
        "by_currency": {
            cur: {k: round(v, 2) for k, v in vals.items()}
            for cur, vals in sorted(by_currency.items())
        },
        "card_balances": meta["card_balances"],
        "sources": {
            "pay_raw_count": meta["pay_raw_count"],
            "bank_biz_raw_count": meta["bank_biz_raw_count"],
            "mac_sms_raw_count": meta["mac_sms_raw_count"],
            "mac_sms_status": meta["mac_sms_status"],
            "dedup_merged_count": meta["dedup_merged_count"],
            "bank_accounts_detected": meta["bank_accounts_detected"],
            "rules_loaded": meta["rules_loaded"],
            "rules_warnings": meta["rules_warnings"],
        },
    }


def export_ledger_csv(entries: list[dict[str, Any]], csv_path: Path) -> Path:
    """Export ledger entries to UTF-8 BOM CSV for clean Excel/Numbers compatibility."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "time",
        "flow_type",
        "category",
        "amount",
        "effective_amount",
        "refund_status",
        "currency",
        "merchant",
        "description",
        "channel_label",
        "bank_name",
        "card_last4",
        "balance_after",
        "merged_sources",
        "classification_reason",
        "id",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for e in entries:
            writer.writerow(
                {
                    "time": e["time"],
                    "flow_type": e["flow_type"],
                    "category": e["category"],
                    "amount": f"{e['amount']:.2f}",
                    "effective_amount": f"{e['effective_amount']:.2f}",
                    "refund_status": e["refund_status"],
                    "currency": e["currency"],
                    "merchant": e["merchant"],
                    "description": e["description"],
                    "channel_label": e["channel_label"],
                    "bank_name": e["bank_name"],
                    "card_last4": e["card_last4"],
                    "balance_after": f"{e['balance_after']:.2f}" if e["balance_after"] is not None else "",
                    "merged_sources": "+".join(e["merged_sources"]),
                    "classification_reason": e["classification_reason"],
                    "id": e["id"],
                }
            )
    return csv_path


def query_ledger_list(
    store: WeChatStore,
    config: AppConfig,
    since: str | None = None,
    until: str | None = None,
    flow_type: str | None = None,
    category: str | None = None,
    channel: str | None = None,
    include_refunded: bool = False,
    limit: int = 100,
    csv_path: Path | None = None,
    rules_path: Path | None = None,
    include_sms: bool | None = None,
    sms_db_path: Path | None = None,
) -> dict[str, Any]:
    """List itemized ledger transactions (hides fully refunded expenses by default unless --include-refunded)."""
    since_ts, until_ts, period_label = resolve_ledger_time_range(since, until)
    rules = load_ledger_rules(rules_path)
    entries, meta = collect_ledger_entries(
        store,
        config,
        since_ts=since_ts,
        until_ts=until_ts,
        rules=rules,
        include_sms=include_sms,
        sms_db_path=sms_db_path,
    )

    ft_filter = (flow_type or "").strip().lower()
    cat_filter = (category or "").strip().lower()
    ch_filter = (channel or "").strip().lower()

    filtered: list[dict[str, Any]] = []
    hidden_full_refunded = 0
    for e in entries:
        if ft_filter and ft_filter != "all" and e["flow_type"] != ft_filter:
            continue
        if (
            not include_refunded
            and e["flow_type"] == "expense"
            and e["refund_status"] == "full_refund"
        ):
            hidden_full_refunded += 1
            continue
        if cat_filter and cat_filter not in e["category"].lower():
            continue
        if ch_filter and ch_filter not in e["channel"].lower() and ch_filter not in e["channel_label"].lower():
            continue
        filtered.append(e)

    total_matched = len(filtered)
    sliced = filtered[:limit] if limit > 0 else filtered

    csv_exported: str | None = None
    if csv_path is not None:
        exported = export_ledger_csv(filtered, csv_path)
        csv_exported = str(exported)

    return {
        "period": {
            "label": period_label,
            "since": format_timestamp(since_ts) if since_ts else None,
            "until": format_timestamp(until_ts) if until_ts else None,
        },
        "count": len(sliced),
        "total_matched": total_matched,
        "hidden_full_refunded": hidden_full_refunded,
        "dedup_merged_count": meta["dedup_merged_count"],
        "mac_sms_status": meta["mac_sms_status"],
        "csv_exported": csv_exported,
        "entries": sliced,
    }

def query_ledger_categories() -> dict[str, Any]:
    """Return the built-in ledger taxonomy across all four flow types."""
    return {
        "flow_types": {
            "expense": {
                "label": "真实支出",
                "categories": list(EXPENSE_CATEGORIES),
            },
            "income": {
                "label": "真实收入",
                "categories": list(INCOME_CATEGORIES),
            },
            "transfer": {
                "label": "内部划转（不计入收支）",
                "categories": list(TRANSFER_CATEGORIES),
            },
            "refund": {
                "label": "退款冲减",
                "categories": list(REFUND_CATEGORIES),
            },
        },
        "channels": dict(CHANNEL_LABELS),
    }


def query_ledger_rules_status(rules_path: Path | None = None) -> dict[str, Any]:
    """Inspect local 0600 ledger_rules.json status without exposing raw personal identifiers."""
    r = load_ledger_rules(rules_path)
    return {
        "path": str(r.path),
        "exists": r.exists,
        "mode": r.mode_octal,
        "mode_ok": r.mode_ok,
        "counts": {
            "self_names": len(r.self_names),
            "self_cards": len(r.self_cards),
            "transfer_keywords": len(r.transfer_keywords),
            "merchant_category_overrides": len(r.merchant_category_overrides),
            "income_keywords": len(r.income_keywords),
            "ignore_keywords": len(r.ignore_keywords),
        },
        "warnings": list(r.warnings),
    }
