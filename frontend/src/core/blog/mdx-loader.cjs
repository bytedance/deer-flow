const { remarkBlogByline } = require("./remark-byline.cjs");

// Turbopack requires serializable loader options. Load the remark plugin here
// so Nextra can reuse its normal MDX compiler in both bundlers.
module.exports = function blogMdxLoader(source) {
  const { nextraLoader, ...options } = this.getOptions();
  const context = Object.create(this);
  context.getOptions = () => ({
    ...options,
    mdxOptions: {
      ...options.mdxOptions,
      remarkPlugins: [
        ...(options.mdxOptions.remarkPlugins ?? []),
        remarkBlogByline,
      ],
    },
  });
  return require(nextraLoader).call(context, source);
};
