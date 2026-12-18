# Security

This system is designed for internal, low-stakes assessments on a trusted
network. Examinee identity is name + employee ID without a password, so do
not expose it to the public internet for high-stakes exams.

- Always set a strong `ADMIN_PASS` in `.env`; there is no default password.
- Keep the `data/` directory (results and uploaded attachments) backed up
  and access-controlled.
- Report security issues privately to the maintainer instead of opening a
  public issue with exploit details.
