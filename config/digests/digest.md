{#-
  推送文案模板 —— 「分档」形态（推特安全流）。
  这是产品文案,不是框架代码:改推送长什么样就改这个文件。

  引擎已经把 LLM 分析出的 bundle 备好成下面这些变量喂进来:
    title          源的展示名（如 推特安全流）
    date           日期 YYYY-MM-DD
    ingest_total   当天入库条数
    day_url        日刊页链接（带不可猜 token）
    must_see       展示的必看条目 [{title, why, url}]（按原顺序，受总条数/字数上限约束）
    recommend      展示的推荐条目 [{title, why, url}]（按原顺序，受总条数/字数上限约束）
    total          本次推送必看+推荐总条数（整体）
    shown          实际展示条数
    omitted        未展示条数（必看+推荐合计）
    trimmed        兼容旧模板的别名，等于 omitted

  只负责布局和文案；数量/字数的装配逻辑在引擎里（doorbell.py）。
-#}
⚡ {{ title }} · {{ date }}
入库 {{ ingest_total }} · 必看 {{ must_see | length }} · 推荐 {{ recommend | length }}
共 {{ total }} 条 · 展示 {{ shown }} 条{% if omitted %} · 另有 {{ omitted }} 条未展示{% endif %}
{% if must_see %}

🔴 **必看**
{% for it in must_see %}
{{ loop.index }}. **{{ it.title }}**
{% if it.why %}
   {{ it.why }}
{% endif %}
   [原文 ↗]({{ it.url }})
{% endfor %}
{% else %}

今日无必看条目。
{% endif %}
{% if recommend %}

🟡 **推荐**
{% for it in recommend %}
- {{ it.title }} [原文 ↗]({{ it.url }})
{% endfor %}
{% endif %}
{% if omitted %}
- …另有 {{ omitted }} 条未展示，见详情
{% endif %}
{% if day_url %}

——
[📖 查看今日详情 →]({{ day_url }})
{% endif %}
