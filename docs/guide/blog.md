# Add a byline to a blog post

List one or more `authors` in the YAML front matter at the top of your MDX
file. Names appear in the order you list them, under the title in the blog
list and on the article page. For translations, update both versions in
[`frontend/src/content/en/posts/`](../../frontend/src/content/en/posts/) and
[`frontend/src/content/zh/posts/`](../../frontend/src/content/zh/posts/).

```yaml
authors:
  - name: Alex Chen
    url: https://example.org/alex
    email: alex@example.org
  - name: Sam Lee
    url: https://github.com/example
    email: sam@example.org
```

Only `name` is required. Set `url` to the full HTTP or HTTPS URL of a GitHub
profile or personal site to make the name a link. Include `email` only for
addresses you want to share publicly. A single author's email appears as a
clickable address. For multiple authors, each supplied email gets an envelope
link beside the name. Hover over the envelope or focus it with the keyboard
to see the address.

If `authors` has no valid names or is absent, the blog uses the single-author
fields `author`, `authorUrl` and `authorEmail`. With no name in either format,
the blog omits the byline.

Start the visible content with a level-one or level-two Markdown heading.
Both `#` and `##` headings and Setext headings underlined with `===` or `---`
work. MDX imports, exports and comments can precede the title. The byline
appears once, directly below the title. If the first visible block is prose,
the article page uses the front matter `title` above the byline.
