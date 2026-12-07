import logging
import os

import uvicorn


def main():
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'))
    uvicorn.run(
        'owui_ui_parity_api.app:create_app',
        factory=True,
        host=os.environ.get('HOST', '0.0.0.0'),
        port=int(os.environ.get('PORT', '8000')),
    )


if __name__ == '__main__':
    main()
