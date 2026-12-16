from calibre.customize import InterfaceActionBase


class CloudSync(InterfaceActionBase):
    name = 'Book Backup'
    description = 'Back up preferred ebook formats to a local or cloud-synced folder.'
    supported_platforms = ['windows', 'osx', 'linux']
    author = 'Book Backup contributors'
    version = (1, 2, 1)
    minimum_calibre_version = (9, 20, 0)
    actual_plugin = 'calibre_plugins.cloud_sync.action:CloudAction'
