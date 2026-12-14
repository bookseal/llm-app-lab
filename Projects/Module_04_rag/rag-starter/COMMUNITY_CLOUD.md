# Streamlit Community Cloud preparation

This app can be selected as the entrypoint at
`Projects/Module_04_rag/rag-starter/streamlit_app.py`. Community Cloud accepts a
dependency file beside a nested entrypoint, so this app has its own
`requirements.txt`; the repository root dependency files are not needed.

## Before deploying

- Keep the GitHub repository private unless you intentionally want the whole
  repository's source visible. Community Cloud checks out the repository root,
  even when the entrypoint is nested.
- Add `ANTHROPIC_API_KEY` only in the app's Community Cloud Secrets setting if
  you choose the default Anthropic provider. Never add it to GitHub, this file,
  or the container image. A free app host does not make LLM inference free.
- This clean checkout does not contain generated index pickles. On first launch,
  the app builds a MiniLM index in memory from the tracked FAA Markdown and
  downloads `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` from
  Hugging Face. The local model cache was about 458 MB. In one macOS mock run,
  first model/index setup took 9.04 seconds; the question flow after warmup took
  0.19 seconds, and the process reached about 900 MB max RSS / 1.8 GB peak
  physical footprint. These are local measurements, not a guarantee for Cloud.
  The BGE champion reached about 3.5 GB physical footprint locally, above
  Community Cloud's approximate 2.7 GB limit. No generated index or chat log is
  written by this app path. A clean cloud run uses MiniLM; the local prebuilt
  BGE champion remains selectable when its ignored index exists.
- Community Cloud Secrets are read through `st.secrets`; the Streamlit adapter
  passes the configured provider key in memory to the existing LLM client. For
  the default provider, the secret name is `ANTHROPIC_API_KEY`. The key is not
  written to a file or logged.
- Before making the app public, configure provider-side usage limits and review
  the rate-limit and spend-control plan. The app's agentic path can make several
  model requests for one visitor question. The app rejects questions longer
  than 1,200 characters, but this is not a substitute for provider spend limits
  or a global daily request budget.

## Community Cloud setup

1. Sign in at <https://share.streamlit.io/> and select **Create app**.
2. Choose the GitHub repository and review its visibility and access permissions.
3. Select the reviewed deployment branch and entrypoint
   `Projects/Module_04_rag/rag-starter/streamlit_app.py`.
4. Choose a Python version supported by the current Community Cloud deployment
   dialog (the local validation used Python 3.15, so do not assume the cloud
   runtime matches it).
5. Keep Secrets empty until the API provider, key ownership, usage limits, and
   public-access policy have been reviewed. If approved, add the key name above
   in the app's **Advanced settings → Secrets** field; enter the value there,
   never in chat or GitHub.
6. Do not click **Deploy** until the branch contents and public/private app
   visibility have been reviewed.
