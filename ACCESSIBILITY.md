# Accessibility

I want everyone who uses this server or works on it to be able to do so, including people who use screen readers, keyboard navigation, magnification, or voice control.

## How you use this server

This server has almost no interface of its own. You talk to it through an AI agent such as Claude, ChatGPT, or Gemini, and the agent's app decides how text, controls, and charts are presented. For the accessibility of those apps, see each company's own documentation.

Signing in uses two pages. Google's sign-in page is Google's. The consent page, where you approve the agent before reaching Google, is served by this server.

## What this project controls

- **Tool results.** Tools return structured data, not images or layout, so your agent can read results aloud, summarize them, or present them however suits you. Values use metric units, and `get_profile` tells the agent your preferred units so it can convert them.
- **The consent page.** It comes from [FastMCP](https://gofastmcp.com). It declares its language, scales on small screens, uses standard buttons that work with a keyboard, and gives its logo alt text.
- **Documentation.** The README and guides use headings, tables of contents, and descriptive link text. They contain no images that carry information, and commands are in text, not screenshots.

## Known limitations

- The consent page has not been tested with a screen reader or audited against [WCAG 2.2](https://www.w3.org/TR/WCAG22/).
- Some documents use tables, which can be slow to navigate with a screen reader.
- Setting up your own copy requires the command line and the Google Cloud console. I can't change the console.

## Report a barrier

If something here is hard or impossible for you to use, start a discussion in [Q&A](https://github.com/tgboyles/mcp-google-health/discussions/new?category=q-a). Say what you were trying to do, what got in the way, and the assistive technology you use, if you're comfortable sharing it. If you would rather not post publicly, email me at the address on [my GitHub profile](https://github.com/tgboyles).

I treat barriers as bugs. If one is in FastMCP or in an agent's app, I will help report it to the people who can fix it.
