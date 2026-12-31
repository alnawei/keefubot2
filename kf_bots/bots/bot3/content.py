"""Exact menus, inline keyboards, URLs, copy, and pricing for Bot3 (synced from real bot3.py).

Bot3 uses tgdomo.com, @DomoFaKaBot, and 80U/月 exclusive proxy pricing.
Strictly isolated from Bot1 and Bot2.
"""

from __future__ import annotations

BOT3_START_KEYBOARD_LAYOUT: tuple[tuple[str, ...], ...] = (
    ("🌐 官网地址", "✈️ Telegram专用代理"),
    ("✨ 代开飞机会员", "🆙 飞机账号"),
    ("🌍 全球VPN定制", "🔰 实名人脸"),
)

BOT3_CALLBACK_PATTERN = "^(site_help|order_help|proxy_personal|proxy_team)$"
BOT3_MAIN_SITE_URL = "https://tgdomo.com"
BOT3_BUY_PERSONAL_BUTTON_TEXT = "🛒 USDT直接购买个人版"
BOT3_BUY_PERSONAL_URL = "https://t.me/DomoFaKaBot"

BOT3_WEBSITE_HTML = (
    "<b>📑 官方使用教程 & 自助下单中心</b>\n"
    "━━━━━━━━━━━━━━━\n"
    "📖 <b>官方使用教程</b>\n"
    "🔹 <a href='https://t.me/JiedianSsr/224 '>电报内置代理使用教程 (必看)</a>\n\n"
    "🔹 【可以认真阅读，每一句话都有用，购买商品了的用户，从第四条开始操作！】\n\n"
    "🛒 <b>自助下单中心</b>\n"
    "🔸 <a href='https://tgdomo.com?code=YT0zJmI9Mw%3D%3D'>TG 代理下单地址 (Telegram专用代理)</a>\n"
    "🔸 <a href='https://tgdomo.com?code=YT04JmI9NTA%3D'>机场节点下单地址 (小火箭)</a>\n"
    "🔸 <a href='https://tgdomo.com?code=YT01JmI9MTM3'>小火箭 Shadowrocket 独享账号</a>\n\n"
    "<i>(很多问题在商品描述、官网公告中已有详细说明)</i>"
)

BOT3_PROXY_HUB_HTML = (
    "<b>✈️ Telegram 官方内置专用代理 (Socks5/MTProto)</b>\n"
    "━━━━━━━━━━━━━━━\n"
    "✅ <b>产品优势</b>：\n"
    "• 无需开启额外VPN，直连电报，不降速。\n"
    "• 隐藏真实IP，保护账号安全，防止被风控。\n"
    "• 支持一键配置，多台设备同步使用。\n\n"
    "💡 <i>请选择您需要的版本了解详细规格及价格：</i>"
)

BOT3_PLAIN_MENU_REPLIES: dict[str, str] = {
    "✨ 代开飞机会员": (
        "<b>🌟 Telegram Premium 高级会员秒开</b>\n\n"
        "<b>【会员资费】</b>\n"
        "✈️  3个月会员：<code>25U</code>\n"
        "✈️  6个月会员：<code>45U</code>\n"
        "✈️ 12个月会员：<code>70U</code>\n"
        "📛 <b>无需密码：</b>只需提供 <u>用户名</u> 即可！\n\n"
        "<b>👑 开通会员六大特权：</b>\n"
        "1️⃣ <b>专属标志：</b>尊贵会员标识及动态头像\n"
        "2️⃣ <b>降低风险：</b>有效防止双向限制，降低注销风险\n"
        "3️⃣ <b>多端登录：</b>手机支持4开，电脑支持6开账号\n"
        "4️⃣ <b>专属表情：</b>会员专属贴纸、表情包无限使用\n"
        "5️⃣ <b>功能翻倍：</b>列表/群组/频道上限等多项功能翻倍\n"
        "6️⃣ <b>极速体验：</b>享受专线带宽，看片秒开不卡顿\n\n"
    ),
    "🆙 飞机账号": (
        "<b>🆙 Telegram 成品账号（老号/稳定号）</b>\n\n"
        "<b>【规格与价格】</b>\n"
        "◈ 普通成品号：<code>10U</code>\n"
        "◈ 半年稳定号：<code>15U</code>\n"
        "◈ 一年超稳号：<code>20U</code>\n\n"
        "<b>【覆盖地区】</b>\n"
        "📍 美国、英国、法国、中国、香港、孟加拉、印度等随机地区\n\n"
    ),
    "🌍 全球VPN定制": (
        "<b>🌍 全球跨平台 VPN 定制服务</b>\n\n"
        "<b>【产品优势】</b>\n"
        "✅ <b>不限制设备数量</b>，支持全家/全公司共享\n"
        "✅ 协议全支持：Socks5, HTTP, VMess, V2ray, 小火箭等\n"
        "✅ 连接方式：扫码一键配置、L2TP、PPTP、Windows端\n\n"
        "—— —— —— —— —— ——\n\n"
        "<b>🚩主流地区（香港、新加坡、日本、韩国、印尼、美国等）</b>\n"
        "🔹 普通线路：<code>60U / 月</code>\n"
        "🔹 优质纯净IP：<code>80U / 月</code>\n"
        "🔹 TikTok运营级：<code>120U / 月</code>\n\n"
        "<b>🚩小众及其他地区（包含中国一线/省会城市）</b>\n"
        "🔸 普通线路：<code>100U / 月</code>\n"
        "🔸 优质纯净IP：<code>120U / 月</code>\n"
        "🔸 TikTok运营级：<code>150U / 月</code>\n\n"
        "—— —— —— —— —— ——\n\n"
        "<b>🛠 其他定制说明：</b>\n"
        "◈ <b>特殊链接：</b>如需windows L2TP、PPTP 等特殊协议，加收 <code>40U</code>\n"
        "⚠️ <i>注：所有节点均保证带宽稳定，适合工作室、外贸及专业运营使用。</i>"
    ),
    "🔰 实名人脸": (
        "<b>☁️ 各类云平台实名账号</b>\n\n"
        "<b>【核心服务】</b>\n"
        "✅ 代付款  ✅ 代充值  ✅ 代购买\n\n"
        "<b>【支持平台】</b>\n"
        "☁️ 阿里云 ｜ 个人/企业实名\n"
        "☁️ 腾讯云 ｜ 个人/企业实名\n"
        "☁️ 华为云 ｜ 个人/企业实名\n"
        "☁️ 天翼云 ｜ 个人/企业实名\n"
        "☁️ 七牛云 ｜ 个人/企业实名\n"
        "☁️ 百度云 ｜ 个人/企业实名\n\n"
        "<b>【适用场景】</b>\n"
        "🔰 各种IDC、网站、CDN分发等\n\n"
        "<b>【资费标准】</b>\n"
        "💰 个人实名：<code>80U</code>\n"
        "💰 企业实名：<code>100U</code>\n\n"
        "✅ <i>有需要的客户请联系人工客服。</i>"
    ),
}

BOT3_CALLBACK_REPLIES: dict[str, str] = {
    "site_help": (
        "<b>🚫 如遇到打不开网站的情况：</b>\n\n"
        "1️⃣ <b>使用谷歌浏览器</b>：兼容性最好。\n"
        "2️⃣ <b>更换网络</b>：关闭 WiFi，切换为手机流量试试。\n"
        "3️⃣ <b>更换高质量代理</b>：您的 VPN 线路可能已被滥用。\n"
        "4️⃣ <b>推荐方案</b>：购买好用的节点 <code>10U/月/100G流量</code>。\n"
        "5️⃣ <b>USDT支付</b>：确定商品后，统一选择 <b>USDT</b> 付款。"
    ),
    "order_help": (
        "<b>🔍 如何查询订单：</b>\n\n"
        "进入平台官网页面 —— 找到<b>右上角</b>按钮 —— 输入购买时留的<b>联系方式</b>即可查询。"
    ),
    "proxy_personal": (
        "<b>✈️ 飞机代理个人版（Socks5）</b>\n\n"
        "<b>【月付】</b>\n"
        "20G     5U\n"
        "50G    15U\n"
        "100G   30U\n\n"
        "<b>【季付】</b>\n"
        "50G    25U\n"
        "100G   30U\n"
        "300G   45U\n\n"
        "<b>【年付】</b>\n"
        "500G   80U\n"
        "1000G  130U\n"
        "3000G  300U\n\n"
        "<b>⚠️ 友情提醒：</b>\n"
        "代理含有异地风控系统，共享泛滥会导致冻结，所以<b>只能一个人使用</b>，一旦冻结不退不换！\n\n"
        "<b>📖 个人版代理使用教程：</b>\n"
        "1、在收藏夹点击链接，进入通道选择页面；\n"
        "<i>（如果进不去，需借助加速器节点）</i>\n"
        "2、进入页面后，关闭第三方加速器节点。点击绿色可连接通道，自动跳转，点击“连接代理”。\n"
        "3、线路不可用的情况，先删掉不可用的代理、重新去启用面板启用就行。另可能是设备连接了VPN，线路冲突，显示代理不可用，建议关闭VPN，重新启用代理。\n"
        "4、如出现网页点击启用不跳转，原因是网页未识别到设备上的电报软件，建议卸载浏览器和电报APP，重新安装尝试。"
    ),
    "proxy_team": (
        "<b>💠 MTProto 独享代理方案</b>\n\n"
        "<b>【资费标准】</b>\n"
        "◈ 独享代理：<code>80U / 月</code>\n"
        "✅ 家庭  ✅ 团队  ✅ 公司\n\n"
        "◈ 广告推广插件：<code>+10U / 月</code>\n\n"
        "<b>【可选地区】</b>\n"
        "📍 新加坡、香港、日本、韩国\n"
        "📍 美国、加拿大、德国、印度等\n\n"
        "—— —— —— —— —— ——\n\n"
        "<b>❓ 什么是代理赞助商（Proxy Sponsor）推广？</b>\n\n"
        "<b>✅ 核心原理：</b>\n"
        "只要用户连接了您的代理，您的频道就会<b>强制置顶显示</b>在用户的会话列表最上方。\n\n"
        "<b>✅ 强制曝光：</b>\n"
        "只有当用户点击并关注了您的频道，该置顶才会消失。这是目前电报生态内<b>转化率最高、粉丝增长最快</b>的引流方式。\n\n"
        "<b>✅ 流量价值：</b>\n"
        "每日千人级别真实活跃用户连接，持续为您的频道注入精准流量，极大提升品牌/业务曝光度。\n\n"
        "📢 <i>需要开通请联系人工客服。</i>"
    ),
}
