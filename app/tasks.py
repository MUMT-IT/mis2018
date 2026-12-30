from app.celery_app import celery


@celery.task(name='app.tasks.ping')
def ping():
    """Small broker/worker smoke test with no application side effects."""
    return {'status': 'pong'}


@celery.task(bind=True, name='app.tasks.docs_query_search')
def docs_query_search(self, query, search_record_id=None):
    """Run semantic DocsQuery lookups and optional AI answer in a worker."""
    import time

    from app.main import app, db

    with app.app_context():
        from app.docs_query.views import (
            _build_related_documents,
            _call_typhoon_short_answer,
            _is_question_query,
            _keyword_search_faqs,
            search_chunks,
            search_faqs,
        )
        from app.docs_query.models import DocsQuerySearch

        started_at = time.perf_counter()
        search_results, search_method = search_chunks(query, return_metadata=True)

        # Publish document matches before the slower FAQ embedding and model call.
        keyword_faq_results = _keyword_search_faqs(query)
        self.update_state(
            state='PROGRESS',
            meta={
                'stage': 'documents',
                'query': query,
                'answer_expected': bool(
                    search_results and _is_question_query(query)
                ),
                'chunks': [
                    {'id': result['chunk_id'], 'similarity': result.get('similarity')}
                    for result in search_results
                ],
                'faqs': [
                    {'id': result['faq'].id, 'similarity': None}
                    for result in keyword_faq_results
                ],
            },
        )

        faq_results = search_faqs(query)
        if faq_results:
            search_method = 'faq+{}'.format(search_method)

        short_answer = None
        if search_results and _is_question_query(query):
            try:
                generated_answer = _call_typhoon_short_answer(query, search_results)
                if generated_answer.strip() != 'ไม่พบข้อมูลที่ตอบคำถามได้อย่างชัดเจน':
                    short_answer = generated_answer
            except Exception:
                app.logger.warning(
                    'Could not generate Docs Query short answer in worker.',
                    exc_info=True,
                )

        related_document_count = len(_build_related_documents(search_results))
        record = db.session.get(DocsQuerySearch, search_record_id) if search_record_id else None
        if record:
            record.result_count = len(search_results) + len(faq_results)
            record.related_document_count = related_document_count
            record.search_method = search_method
            record.response_time_ms = round((time.perf_counter() - started_at) * 1000)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                app.logger.exception('Could not update Docs Query async search statistics.')

        return {
            'query': query,
            'chunks': [
                {'id': result['chunk_id'], 'similarity': result.get('similarity')}
                for result in search_results
            ],
            'faqs': [
                {'id': result['faq'].id, 'similarity': result.get('similarity')}
                for result in faq_results
            ],
            'search_method': search_method,
            'short_answer': short_answer,
        }
