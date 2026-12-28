const hiddenBlocks = new Set([
  "yaml",
  "mdxjsEsm",
  "definition",
  "footnoteDefinition",
]);

function isVisibleBlock(node) {
  // Standalone MDX comments have an empty expression body.
  if (node.type === "mdxFlowExpression")
    return node.data?.estree?.body.length !== 0;
  return !hiddenBlocks.has(node.type);
}

// Insert one slot before Nextra builds the TOC, leaving all headings intact.
exports.remarkBlogByline = function remarkBlogByline() {
  return (tree, file) => {
    if (!/[/\\]content[/\\][^/\\]+[/\\]posts[/\\]/.test(file.path)) return;

    const index = tree.children.findIndex(isVisibleBlock);
    const first = tree.children[index];
    const hasTitle = first?.type === "heading" && first.depth <= 2;
    tree.children.splice(hasTitle ? index + 1 : 0, 0, {
      type: "mdxJsxFlowElement",
      name: "BlogByline",
      attributes: hasTitle
        ? []
        : [{ type: "mdxJsxAttribute", name: "showTitle", value: null }],
      children: [],
    });
  };
};
