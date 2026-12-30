import os

import click
import requests


DEFAULT_API_URL = 'https://api.opentyphoon.ai/v1/chat/completions'
DEFAULT_MODEL = 'typhoon-v2.5-30b-a3b-instruct'


def register_commands(app):
    @app.cli.command('test-typhoon-api')
    @click.option('--timeout', type=click.IntRange(min=1), default=120, show_default=True)
    @click.option('--model', default=None, help='Override SCB_TYPHOON_MODEL for this request.')
    def test_typhoon_api(timeout, model):
        """Check whether the configured Typhoon chat API responds successfully."""
        api_key = os.getenv('SCB_TYPHOON_API_KEY')
        if not api_key:
            raise click.ClickException('SCB_TYPHOON_API_KEY environment variable is not set.')

        selected_model = model or os.getenv('SCB_TYPHOON_MODEL', DEFAULT_MODEL)
        click.echo(f'API URL: {DEFAULT_API_URL}')
        click.echo(f'Model: {selected_model}')

        try:
            response = requests.post(
                DEFAULT_API_URL,
                headers={
                    'Authorization': f'Bearer {api_key}',
                    'Content-Type': 'application/json',
                },
                json={
                    'model': selected_model,
                    'messages': [
                        {
                            'role': 'user',
                            'content': 'Reply with exactly: Typhoon API is working.',
                        }
                    ],
                    'max_tokens': 32,
                    'temperature': 0,
                },
                timeout=timeout,
            )
        except requests.Timeout as exc:
            raise click.ClickException(
                f'Typhoon did not respond within {timeout} seconds. '
                'Retry with a larger --timeout value if needed.'
            ) from exc
        except requests.RequestException as exc:
            raise click.ClickException(f'Typhoon request failed: {exc}') from exc

        click.echo(f'HTTP status: {response.status_code}')
        if not response.ok:
            error_body = response.text[:1000]
            raise click.ClickException(f'Typhoon API returned an error: {error_body}')

        try:
            payload = response.json()
        except ValueError as exc:
            raise click.ClickException('Typhoon API returned invalid JSON.') from exc

        try:
            content = payload['choices'][0]['message']['content']
        except (KeyError, IndexError, TypeError) as exc:
            raise click.ClickException(
                'Typhoon response is missing choices[0].message.content.'
            ) from exc

        if not isinstance(content, str) or not content.strip():
            raise click.ClickException('Typhoon API returned an empty message.')

        click.echo('Typhoon API check: OK')
        click.echo(f'Response: {content.strip()[:500]}')
