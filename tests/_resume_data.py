"""Fictional candidate data for resume tests (no real personal data)."""

PROFILE = {
    "name": "Alex Example", "email": "alex@example.com", "phone": "(555) 010-0100", "location": "Springfield, US",
    "links": {"github": "github.com/alexexample"},
    "education": [{"school": "Example University", "degree": "BS", "field": "Computer Science",
                   "start": "2021", "end": "2025"}],
}


def _b(i, text, tags, metrics=()):
    return {"id": i, "text": text, "tags": list(tags), "metrics": list(metrics)}


MASTER = {
    "roles": [
        {"id": "acme", "company": "Acme & Sons", "title": "ML Intern", "start": "2024-06", "end": "2024-09",
         "bullets": [
             _b("acme-1", "Built LLM evaluation pipelines in Python, cutting review time by 40%.",
                ["llm", "python", "evaluation"], ["40%"]),
             _b("acme-2", "Served PyTorch models on Kubernetes with Docker.", ["pytorch", "kubernetes", "docker"]),
             _b("acme-3", "Wrote SQL dashboards for the data team.", ["sql", "analytics"]),
         ]},
        {"id": "sup-lab", "company": "Example Lab", "title": "Research Assistant", "start": "2023", "end": "2024",
         "bullets": [_b("sup-1", "Trained Spark ETL jobs processing 2M rows daily.", ["spark", "etl"], ["2M"])]},
    ],
    "projects": [
        {"id": "proj", "name": "RAG Bot",
         "bullets": [_b("proj-1", "Built a RAG chatbot in Python.", ["rag", "python"])]},
    ],
    "skills": [
        {"id": "sk-py", "name": "Python", "aliases": [], "category": "Languages"},
        {"id": "sk-sql", "name": "SQL", "aliases": [], "category": "Languages"},
        {"id": "sk-torch", "name": "PyTorch", "aliases": ["torch"], "category": "ML"},
        {"id": "sk-k8s", "name": "Kubernetes", "aliases": ["k8s"], "category": "Tools"},
        {"id": "sk-docker", "name": "Docker", "aliases": [], "category": "Tools"},
    ],
}

VARIANTS = {
    "variants": {
        "ml": {"title": "ML Engineer", "summary": "ML engineer",
               "sections": {"experience": ["acme-1", "acme-2", "acme-3"], "projects": ["proj-1"],
                            "skills": ["sk-py", "sk-sql", "sk-torch", "sk-k8s", "sk-docker"]}},
    }
}
