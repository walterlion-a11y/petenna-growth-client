/* Petenna Companion Extension — 13-platform metadata & editor selectors
 * STRICT SAFETY INVARIANT:
 *   - Title, body, and digest input selectors ONLY.
 *   - NEVER includes any publish, post, submit, share, like, or follow selectors.
 */
(function (root) {
  "use strict";

  const PLATFORM_ORDER = [
    "xiaohongshu",
    "wechat",
    "douyin",
    "channels",
    "zhihu",
    "bilibili",
    "toutiao",
    "x",
    "facebook",
    "linkedin",
    "threads",
    "instagram",
    "tiktok",
  ];

  const PLATFORM_META = {
    xiaohongshu: {
      key: "xiaohongshu",
      name: "小红书",
      shortName: "小红书",
      publishUrl: "https://creator.xiaohongshu.com/publish/publish?target=image",
      domains: ["xiaohongshu.com", "xhslink.com"],
      highRisk: true,
      quickEntry: true,
      region: "domestic",
      maxTitleLength: 20,
      titleSelectors: [
        'input[placeholder*="填写标题"]',
        'input[placeholder*="标题"]',
        "input.d-text",
      ],
      bodySelectors: [
        ".ql-editor",
        ".ProseMirror",
        'div[contenteditable="true"]',
        'textarea[placeholder*="正文"]',
        'textarea[placeholder*="描述"]',
      ],
    },
    wechat: {
      key: "wechat",
      name: "微信公众号",
      shortName: "公众号",
      publishUrl: "https://mp.weixin.qq.com/",
      domains: ["mp.weixin.qq.com"],
      highRisk: false,
      quickEntry: true,
      region: "domestic",
      maxTitleLength: 64,
      titleSelectors: [
        "#title",
        'input[placeholder*="请在这里输入标题"]',
        'textarea[placeholder*="请在这里输入标题"]',
        ".title-editor__input .ProseMirror",
      ],
      bodySelectors: [
        ".rich_media_content .ProseMirror",
        ".ProseMirror",
        'div[contenteditable="true"]',
      ],
      digestSelectors: [
        "#js_description",
        'textarea[placeholder*="摘要"]',
        'textarea[placeholder*="选填"]',
      ],
    },
    douyin: {
      key: "douyin",
      name: "抖音",
      shortName: "抖音",
      publishUrl: "https://creator.douyin.com/creator-micro/content/upload",
      domains: ["douyin.com"],
      highRisk: true,
      quickEntry: true,
      region: "domestic",
      maxTitleLength: 30,
      titleSelectors: [
        'input[placeholder*="填写作品标题"]',
        'input[placeholder*="添加作品标题"]',
        'input[placeholder*="标题"]',
      ],
      bodySelectors: [
        '.zone-container[contenteditable="true"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="作品简介"]',
        'textarea[placeholder*="描述"]',
      ],
    },
    channels: {
      key: "channels",
      name: "微信视频号",
      shortName: "视频号",
      publishUrl: "https://channels.weixin.qq.com/platform/post/create",
      domains: ["channels.weixin.qq.com"],
      highRisk: true,
      quickEntry: true,
      region: "domestic",
      maxTitleLength: 16,
      titleSelectors: [
        'input[placeholder*="概括视频主要内容"]',
        'input[placeholder*="填写短标题"]',
        'input[placeholder*="短标题"]',
        ".short-title-wrap input",
        ".post-short-title-wrap input",
        'input[placeholder*="标题"]',
      ],
      bodySelectors: [
        '.input-editor[data-placeholder*="添加描述"]',
        ".post-desc-box .input-editor",
        ".input-editor",
        '[data-placeholder*="添加描述"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="添加描述"]',
        'textarea[placeholder*="描述"]',
      ],
    },
    zhihu: {
      key: "zhihu",
      name: "知乎",
      shortName: "知乎",
      publishUrl: "https://zhuanlan.zhihu.com/write",
      domains: ["zhihu.com"],
      highRisk: false,
      quickEntry: true,
      region: "domestic",
      maxTitleLength: 100,
      titleSelectors: [
        'textarea[placeholder*="请输入标题"]',
        'input[placeholder*="请输入标题"]',
      ],
      bodySelectors: [
        ".public-DraftEditor-content",
        ".ProseMirror",
        'div[contenteditable="true"]',
      ],
    },
    bilibili: {
      key: "bilibili",
      name: "B站",
      shortName: "B站",
      publishUrl: "https://member.bilibili.com/platform/upload/video/frame",
      domains: ["bilibili.com"],
      highRisk: false,
      quickEntry: false,
      region: "domestic",
      maxTitleLength: 80,
      titleSelectors: [
        'input[placeholder*="标题"]',
        'input[maxlength="80"]',
      ],
      bodySelectors: [
        "div.ql-editor",
        'textarea[placeholder*="简介"]',
        'div[contenteditable="true"]',
      ],
    },
    toutiao: {
      key: "toutiao",
      name: "今日头条",
      shortName: "头条",
      publishUrl: "https://mp.toutiao.com/profile_v4/graphic/publish",
      domains: ["toutiao.com"],
      highRisk: false,
      quickEntry: false,
      region: "domestic",
      maxTitleLength: 30,
      titleSelectors: [
        'textarea[placeholder*="请输入文章标题"]',
        'textarea[placeholder*="标题"]',
        'input[placeholder*="请输入文章标题"]',
      ],
      bodySelectors: [
        ".ProseMirror",
        'div[contenteditable="true"]',
      ],
    },
    x: {
      key: "x",
      name: "X (Twitter)",
      shortName: "X",
      publishUrl: "https://x.com/compose/post",
      domains: ["x.com", "twitter.com"],
      highRisk: false,
      quickEntry: true,
      region: "global",
      maxTitleLength: 280,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        'div[data-testid="tweetTextarea_0"]',
        'div[role="textbox"][data-testid*="tweetTextarea"]',
        'div[role="textbox"][contenteditable="true"]',
      ],
    },
    facebook: {
      key: "facebook",
      name: "Facebook",
      shortName: "Facebook",
      publishUrl: "https://www.facebook.com/",
      domains: ["facebook.com", "fb.com"],
      highRisk: false,
      quickEntry: false,
      region: "global",
      maxTitleLength: 200,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        '[role="dialog"] [contenteditable="true"][role="textbox"]',
        '[role="dialog"] [contenteditable="true"]',
        '[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
      ],
    },
    linkedin: {
      key: "linkedin",
      name: "LinkedIn",
      shortName: "LinkedIn",
      publishUrl: "https://www.linkedin.com/feed/",
      domains: ["linkedin.com"],
      highRisk: false,
      quickEntry: true,
      region: "global",
      maxTitleLength: 150,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        '.ql-editor[contenteditable="true"]',
        '[role="dialog"] .ql-editor',
        '[role="dialog"] [contenteditable="true"]',
        '[role="textbox"][contenteditable="true"]',
      ],
    },
    threads: {
      key: "threads",
      name: "Threads",
      shortName: "Threads",
      publishUrl: "https://www.threads.net/",
      domains: ["threads.net", "threads.com"],
      highRisk: false,
      quickEntry: false,
      region: "global",
      maxTitleLength: 500,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        '[role="dialog"] [contenteditable="true"][role="textbox"]',
        '[role="dialog"] [contenteditable="true"]',
        '[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
      ],
    },
    instagram: {
      key: "instagram",
      name: "Instagram",
      shortName: "Instagram",
      publishUrl: "https://www.instagram.com/",
      domains: ["instagram.com"],
      highRisk: true,
      quickEntry: true,
      region: "global",
      maxTitleLength: 150,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        '[role="dialog"] [aria-label*="caption" i][contenteditable="true"]',
        '[role="dialog"] [contenteditable="true"][role="textbox"]',
        '[role="dialog"] [contenteditable="true"]',
        'textarea[aria-label*="caption" i]',
        'div[contenteditable="true"][role="textbox"]',
      ],
    },
    tiktok: {
      key: "tiktok",
      name: "TikTok",
      shortName: "TikTok",
      publishUrl: "https://www.tiktok.com/tiktokstudio/upload",
      domains: ["tiktok.com"],
      highRisk: true,
      quickEntry: true,
      region: "global",
      maxTitleLength: 150,
      singleFieldComposer: true,
      titleSelectors: [],
      bodySelectors: [
        ".public-DraftEditor-content",
        '[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="caption" i]',
      ],
    },
  };

  function detectPlatformFromUrl(url) {
    if (!url || typeof url !== "string") {
      return "";
    }
    let parsed;
    try {
      parsed = new URL(url);
    } catch (_err) {
      return "";
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "";
    }
    const host = (parsed.hostname || "").toLowerCase();
    if (!host) {
      return "";
    }
    for (let i = 0; i < PLATFORM_ORDER.length; i += 1) {
      const key = PLATFORM_ORDER[i];
      const meta = PLATFORM_META[key];
      if (!meta || !Array.isArray(meta.domains)) {
        continue;
      }
      for (let j = 0; j < meta.domains.length; j += 1) {
        const domain = meta.domains[j].toLowerCase();
        if (host === domain || host.endsWith("." + domain)) {
          return key;
        }
      }
    }
    return "";
  }

  root.PLATFORM_ORDER = PLATFORM_ORDER;
  root.PLATFORM_META = PLATFORM_META;
  root.detectPlatformFromUrl = detectPlatformFromUrl;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      PLATFORM_ORDER,
      PLATFORM_META,
      detectPlatformFromUrl,
    };
  }
})(typeof window !== "undefined" ? window : globalThis);
